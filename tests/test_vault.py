"""Vault: encryption, tamper resistance, grants, approval flow, audit hygiene."""

import dataclasses
import json
import os
import stat
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from gigamind import config, db, vault

SECRET = "hunter2-SECRET-value-9d3f"
USER = "alice-login"
NOTES = "recovery code 1234-5678"
TOKEN = "test-notification-token"


class FakeNotifier:
    """In-memory stand-in for the vm-dashboard notification Producer API."""

    def __init__(self):
        self.records: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.counter = 0
        self.fail_post = False
        self.redirect = False
        self.auto: bool | None = None  # answer new approvals on first poll

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": "Unauthorized"})
        if self.redirect:
            return httpx.Response(302, headers={"location": "http://evil.example/"})
        path = request.url.path
        if request.method == "POST" and path == "/notifications":
            if self.fail_post:
                return httpx.Response(500, json={"error": "boom"})
            body = json.loads(request.content)
            self.counter += 1
            nid = f"note-{self.counter}"
            kind = body.get("kind", "notification")
            self.records[nid] = {
                **body,
                "id": nid,
                "status": "completed" if kind == "notification" else "pending",
            }
            return httpx.Response(202, json={"id": nid, "saved": True, "pushStatus": "queued"})
        if request.method == "GET" and path.startswith("/notifications/"):
            record = self.records.get(path.rsplit("/", 1)[-1])
            if record is None:
                return httpx.Response(404, json={"error": "Not Found"})
            if record["status"] == "pending" and self.auto is not None:
                self.answer(record["id"], self.auto)
            return httpx.Response(200, json=record)
        if request.method == "POST" and path.endswith("/cancel"):
            record = self.records[path.split("/")[-2]]
            if record["status"] == "pending":
                record["status"] = "cancelled"
            return httpx.Response(200, json=record)
        return httpx.Response(404, json={"error": "Not Found"})

    def answer(self, nid: str, value: bool, answered_at: datetime | None = None):
        record = self.records[nid]
        record["status"] = "answered"
        record["response"] = {"value": value}
        if answered_at is not None:
            # The real vm-dashboard service records the answer time as response.respondedAt.
            record["response"]["respondedAt"] = answered_at.isoformat()

    def approvals(self) -> list[dict]:
        return [r for r in self.records.values() if r.get("kind") == "approval"]

    def dump(self) -> str:
        return json.dumps(self.records) + " ".join(str(r.url) + (r.content or b"").decode() for r in self.requests)


@pytest.fixture
def notifier(monkeypatch, tmp_path):
    new = dataclasses.replace(
        config.settings,
        vault_key_file=str(tmp_path / "keys" / "vault.key"),
        vm_notifications_url="http://127.0.0.1:10001",
        vm_notifications_token=TOKEN,
    )
    monkeypatch.setattr(config, "settings", new)
    fake = FakeNotifier()
    monkeypatch.setattr(
        vault,
        "_http_client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(fake.handler), timeout=timeout),
    )
    monkeypatch.setattr(vault.time, "sleep", lambda s: None)
    return fake


def make_item(label="github", client="claude"):
    return vault.vault_set(
        label, SECRET, client=client, category="password", username=USER, url="https://x.test", notes=NOTES
    )


def audit(db_conn, **where):
    clause = " AND ".join(f"{k} = %s" for k in where) or "true"
    return db_conn.execute(
        f"SELECT * FROM vault_audit WHERE {clause} ORDER BY id", tuple(where.values())
    ).fetchall()


def grant(db_conn, grant_id):
    return db_conn.execute("SELECT * FROM vault_grants WHERE id = %s", (grant_id,)).fetchone()


# --------------------------------------------------------------------------- encryption


def test_set_encrypts_and_returns_metadata_only(notifier, db_conn):
    meta = make_item()
    assert set(meta) == {"id", "label", "category", "updated_at"}
    assert meta["id"].startswith("vlt_") and meta["category"] == "password"
    row = db_conn.execute("SELECT * FROM vault_items").fetchone()
    blob = bytes(row["ciphertext"])
    for needle in (SECRET, USER, NOTES):
        assert needle.encode() not in blob
    assert len(bytes(row["nonce"])) == 12 and row["key_version"] == 1
    decrypted = vault.decrypt_payload(
        row["id"], row["label"], row["key_version"], row["nonce"], row["ciphertext"]
    )
    assert decrypted == {"value": SECRET, "username": USER, "url": "https://x.test", "notes": NOTES}


def test_master_key_file_is_created_0600_and_stable(notifier, tmp_path):
    path = tmp_path / "keys" / "vault.key"
    assert not path.exists()
    make_item()
    assert path.read_bytes() and len(path.read_bytes()) == 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    before = path.read_bytes()
    make_item("second")
    assert path.read_bytes() == before


def test_group_readable_key_file_is_refused(notifier, tmp_path):
    make_item()
    path = tmp_path / "keys" / "vault.key"
    os.chmod(path, 0o640)
    with pytest.raises(vault.VaultKeyError, match="0600"):
        make_item("another")


def test_missing_key_with_existing_items_is_not_silently_regenerated(notifier, tmp_path):
    make_item()
    (tmp_path / "keys" / "vault.key").unlink()
    with pytest.raises(vault.VaultKeyError, match="missing"):
        make_item("another")
    assert not (tmp_path / "keys" / "vault.key").exists()


def test_master_key_never_stored_in_database(notifier, tmp_path, db_conn):
    make_item()
    key = (tmp_path / "keys" / "vault.key").read_bytes()
    for table in ("vault_items", "vault_grants", "vault_audit", "activity", "oauth_state"):
        dumped = db_conn.execute(f"SELECT t::text AS x FROM {table} t").fetchall()
        assert all(key.hex() not in r["x"] for r in dumped)
    items = db_conn.execute("SELECT * FROM vault_items").fetchone()
    assert key not in bytes(items["ciphertext"]) + bytes(items["nonce"])


def test_upsert_by_label_keeps_id_and_rotates_nonce(notifier, db_conn):
    first = make_item()
    old = db_conn.execute("SELECT * FROM vault_items").fetchone()
    db_conn.rollback()
    second = vault.vault_set("github", "new-secret", client="claude")
    assert second["id"] == first["id"]
    new = db_conn.execute("SELECT * FROM vault_items").fetchone()
    assert bytes(new["nonce"]) != bytes(old["nonce"]) and bytes(new["ciphertext"]) != bytes(
        old["ciphertext"]
    )
    value = vault.decrypt_payload(new["id"], new["label"], new["key_version"], new["nonce"], new["ciphertext"])
    assert value["value"] == "new-secret"
    assert db_conn.execute("SELECT count(*) AS n FROM vault_items").fetchone()["n"] == 1


def test_label_swap_and_ciphertext_swap_fail_authentication(notifier, db_conn):
    make_item("one")
    vault.vault_set("two", "other-secret", client="claude")
    one, two = db_conn.execute("SELECT * FROM vault_items ORDER BY label").fetchall()

    def decrypt(item, **override):
        args = dict(
            item_id=item["id"],
            label=item["label"],
            key_version=item["key_version"],
            nonce=item["nonce"],
            ciphertext=item["ciphertext"],
        )
        args.update(override)
        return vault.decrypt_payload(
            args["item_id"], args["label"], args["key_version"], args["nonce"], args["ciphertext"]
        )

    assert decrypt(one)["value"] == SECRET
    with pytest.raises(vault.VaultError, match="authentication"):
        decrypt(one, label="two")  # label swapped (AAD)
    with pytest.raises(vault.VaultError, match="authentication"):
        decrypt(one, ciphertext=two["ciphertext"], nonce=two["nonce"])  # ciphertext moved between rows
    with pytest.raises(vault.VaultError, match="authentication"):
        decrypt(one, key_version=2)  # key version swapped (AAD + HKDF info)
    with pytest.raises(vault.VaultError, match="authentication"):
        decrypt(one, item_id=two["id"])  # id swapped (AAD + HKDF salt)
    flipped = bytearray(bytes(one["ciphertext"]))
    flipped[0] ^= 1
    with pytest.raises(vault.VaultError, match="authentication"):
        decrypt(one, ciphertext=bytes(flipped))


def test_tampered_row_cannot_be_claimed(notifier, db_conn):
    make_item()
    db_conn.execute("UPDATE vault_items SET label = 'renamed'")
    db_conn.commit()
    notifier.auto = True
    with pytest.raises(vault.VaultError, match="authentication"):
        vault.vault_request_read("renamed", "need it", client="claude")
    assert "claim_failed" in [a["action"] for a in audit(db_conn)]


def test_input_validation(notifier):
    with pytest.raises(vault.VaultError):
        vault.vault_set("", "x", client="c")
    with pytest.raises(vault.VaultError):
        vault.vault_set("bad\nlabel", "x", client="c")
    with pytest.raises(vault.VaultError):
        vault.vault_set("ok", "", client="c")
    with pytest.raises(vault.VaultError, match="Category"):
        vault.vault_set("ok", "x", client="c", category="bogus")
    with pytest.raises(vault.VaultError):
        vault.vault_set("ok", "x" * (vault.MAX_VALUE_CHARS + 1), client="c")


def test_schema_has_no_search_columns(db_conn):
    columns = {
        r["column_name"]
        for r in db_conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name IN "
            "('vault_items','vault_grants','vault_audit')"
        ).fetchall()
    }
    assert not columns & {"embedding", "tsv"}


def test_vault_never_reachable_from_search(notifier, fake_embedding):
    from gigamind import search

    make_item("zebra-bank-login")
    for query in ("zebra-bank-login", SECRET, USER, "github", "vault password"):
        assert search.search(query) == []


# --------------------------------------------------------------------------- list / delete


def test_list_and_delete(notifier, db_conn):
    make_item("b-item")
    vault.vault_set("a-item", "x", client="claude", category="api_key")
    items = vault.vault_list(client="claude")
    assert [i["label"] for i in items] == ["a-item", "b-item"]
    assert set(items[0]) == {"id", "label", "category", "updated_at"}
    assert vault.vault_delete("a-item", client="claude") == {"deleted": True, "label": "a-item"}
    with pytest.raises(vault.VaultNotFound):
        vault.vault_delete("a-item", client="claude")
    assert [a["action"] for a in audit(db_conn, client="claude")] == [
        "set", "set", "list", "delete",
    ]
    assert audit(db_conn, action="delete")[0]["label"] == "a-item"


def test_passive_notification_failure_does_not_break_set(notifier, db_conn):
    notifier.fail_post = True
    make_item()
    assert db_conn.execute("SELECT count(*) AS n FROM vault_items").fetchone()["n"] == 1


def test_set_sends_passive_notification_without_secrets(notifier):
    make_item()
    note = notifier.records["note-1"]
    assert note["kind"] == "notification" and "github" in note["body"] and "claude" in note["body"]
    assert SECRET not in notifier.dump() and USER not in notifier.dump() and NOTES not in notifier.dump()


# --------------------------------------------------------------------------- approval flow


def test_approved_read_returns_value_and_consumes_grant(notifier, db_conn):
    make_item()
    notifier.auto = True
    result = vault.vault_request_read("github", "deploying the site", client="claude")
    assert result["status"] == "approved"
    assert result["value"] == {"value": SECRET, "username": USER, "url": "https://x.test", "notes": NOTES}
    row = db_conn.execute("SELECT * FROM vault_grants").fetchone()
    assert row["status"] == "consumed" and row["consumed_at"] and row["client"] == "claude"
    assert row["id"].startswith("vgr_") and row["notification_ref"] == "note-2"

    # The phone saw a high-priority approval naming client, label and reason, expiring in 5 min.
    approval = notifier.approvals()[0]
    assert approval["priority"] == "high"
    description = approval["action"]["description"]
    assert "github" in description and "claude" in description and "deploying the site" in description
    expires = datetime.fromisoformat(approval["expiresAt"].replace("Z", "+00:00"))
    assert 290 < (expires - datetime.now(timezone.utc)).total_seconds() <= 300
    assert approval["dedupeKey"] == row["id"]
    request = [r for r in notifier.requests if r.method == "POST" and json.loads(r.content).get("kind") == "approval"][0]
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert [a["action"] for a in audit(db_conn, client="claude")] == [
        "set", "request", "approved", "claimed",
    ]


def test_secret_never_reaches_notifications_audit_or_logs(notifier, db_conn, caplog):
    make_item()
    notifier.auto = True
    with caplog.at_level("DEBUG"):
        vault.vault_request_read("github", "deploying", client="claude")
    for needle in (SECRET, USER, NOTES):
        assert needle not in notifier.dump()
        assert needle not in caplog.text
        dumped = db_conn.execute("SELECT a::text AS x FROM vault_audit a").fetchall()
        assert all(needle not in r["x"] for r in dumped)
        grants = db_conn.execute("SELECT g::text AS x FROM vault_grants g").fetchall()
        assert all(needle not in r["x"] for r in grants)


def test_pending_then_claim_after_approval(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    assert first["status"] == "pending" and first["approval_id"].startswith("vgr_")
    assert "value" not in first
    # Not approved yet: claim keeps reporting pending and reveals nothing.
    assert vault.vault_claim(first["approval_id"], client="claude")["status"] == "pending"
    notifier.answer(notifier.approvals()[0]["id"], True)
    claimed = vault.vault_claim(first["approval_id"], client="claude")
    assert claimed["status"] == "approved" and claimed["value"]["value"] == SECRET
    # Single use.
    with pytest.raises(vault.VaultError, match="cannot be claimed"):
        vault.vault_claim(first["approval_id"], client="claude")
    assert grant(db_conn, first["approval_id"])["status"] == "consumed"
    actions = [a["action"] for a in audit(db_conn)]
    assert actions.count("claimed") == 1 and "claim_rejected" in actions


def test_denied_path(notifier, db_conn):
    make_item()
    notifier.auto = False
    result = vault.vault_request_read("github", "need it", client="claude")
    assert result["status"] == "denied" and "value" not in result
    assert vault.vault_claim(result["approval_id"], client="claude")["status"] == "denied"
    assert grant(db_conn, result["approval_id"])["status"] == "denied"
    assert "denied" in [a["action"] for a in audit(db_conn)]
    assert "claimed" not in [a["action"] for a in audit(db_conn)]


def test_cancelled_request_counts_as_denied(notifier):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    notifier.records["note-2"]["status"] = "cancelled"
    assert vault.vault_claim(first["approval_id"], client="claude")["status"] == "denied"


def test_claim_is_bound_to_the_requesting_client(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    notifier.answer(notifier.approvals()[0]["id"], True)
    with pytest.raises(vault.VaultError, match="cannot be claimed"):
        vault.vault_claim(first["approval_id"], client="mallory")
    rejected = audit(db_conn, action="claim_rejected")
    assert rejected and rejected[0]["client"] == "mallory"
    # The thief's attempt did not burn the grant; the real client can still claim it.
    assert vault.vault_claim(first["approval_id"], client="claude")["value"]["value"] == SECRET
    # And unknown ids give the same answer as foreign ids.
    with pytest.raises(vault.VaultError, match="cannot be claimed"):
        vault.vault_claim("vgr_doesnotexist", client="claude")


def test_claim_window_is_two_minutes_from_approval(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    notifier.answer(notifier.approvals()[0]["id"], True)
    vault._sync_grant(first["approval_id"])
    db_conn.rollback()
    assert grant(db_conn, first["approval_id"])["status"] == "approved"
    db_conn.execute("UPDATE vault_grants SET decided_at = now() - interval '121 seconds'")
    db_conn.commit()
    with pytest.raises(vault.VaultError, match="2 minutes"):
        vault.vault_claim(first["approval_id"], client="claude")
    assert grant(db_conn, first["approval_id"])["status"] == "expired"
    db_conn.rollback()
    assert "expired" in [a["action"] for a in audit(db_conn)]


def test_claim_just_inside_window_works(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    notifier.answer(notifier.approvals()[0]["id"], True)
    vault._sync_grant(first["approval_id"])
    db_conn.execute("UPDATE vault_grants SET decided_at = now() - interval '110 seconds'")
    db_conn.commit()
    assert vault.vault_claim(first["approval_id"], client="claude")["status"] == "approved"


def test_approval_window_expiry(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    row = grant(db_conn, first["approval_id"])
    assert 295 < (row["expires_at"] - datetime.now(timezone.utc)).total_seconds() <= 300
    db_conn.rollback()
    db_conn.execute("UPDATE vault_grants SET expires_at = now() - interval '1 second'")
    db_conn.commit()
    result = vault.vault_claim(first["approval_id"], client="claude")
    assert result == {"status": "expired", "approval_id": first["approval_id"]}
    assert notifier.records["note-2"]["status"] == "cancelled"  # phone prompt withdrawn
    # An approval that arrives after the deadline (no answer time) is not honoured.
    assert vault.vault_claim(first["approval_id"], client="claude")["status"] == "expired"


def test_late_observation_of_in_window_approval_is_honoured(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    # The phone answered 30s ago; the 5-minute window closed 1s ago. The answer time proves
    # the approval was inside the window, so it still counts (decided_at = answer time).
    notifier.answer(
        notifier.approvals()[0]["id"], True, answered_at=datetime.now(timezone.utc) - timedelta(seconds=30)
    )
    db_conn.execute("UPDATE vault_grants SET expires_at = now() - interval '1 second'")
    db_conn.commit()
    assert vault.vault_claim(first["approval_id"], client="claude")["status"] == "approved"


def test_approval_after_window_with_answer_time_outside_is_expired(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    # The phone answered 10s ago, but the 5-minute window closed 60s ago.
    notifier.answer(
        notifier.approvals()[0]["id"], True, answered_at=datetime.now(timezone.utc) - timedelta(seconds=10)
    )
    db_conn.execute("UPDATE vault_grants SET expires_at = now() - interval '60 seconds'")
    db_conn.commit()
    assert vault.vault_claim(first["approval_id"], client="claude")["status"] == "expired"


def test_phone_unreachable_fails_closed(notifier, db_conn):
    make_item()
    notifier.fail_post = True
    with pytest.raises(vault.VaultError, match="phone"):
        vault.vault_request_read("github", "need it", client="claude")
    assert db_conn.execute("SELECT status FROM vault_grants").fetchone()["status"] == "expired"


def test_missing_notification_token_fails_closed(notifier, monkeypatch, db_conn):
    make_item()
    monkeypatch.setattr(
        config, "settings", dataclasses.replace(config.settings, vm_notifications_token="")
    )
    with pytest.raises(vault.VaultError, match="phone"):
        vault.vault_request_read("github", "need it", client="claude")


def test_notification_redirect_is_refused_and_token_not_leaked(notifier):
    notifier.redirect = True
    with pytest.raises(vault.NotificationError) as err:
        vault._post_notification({"title": "t"})
    assert "redirect" in str(err.value) and TOKEN not in str(err.value)


def test_unknown_label_and_audit(notifier, db_conn):
    with pytest.raises(vault.VaultNotFound):
        vault.vault_request_read("nope", "need it", client="claude")
    assert audit(db_conn, action="request")[0]["reason"] == "unknown label"
    assert not notifier.approvals()


def test_reason_required_and_sanitised(notifier):
    make_item()
    with pytest.raises(vault.VaultError, match="reason"):
        vault.vault_request_read("github", "   ", client="claude")
    vault.vault_request_read("github", "line1\nline2\x00" + "x" * 1000, client="claude", wait_seconds=0)
    approval = notifier.approvals()[0]
    assert "\n" not in approval["body"] and "\x00" not in approval["body"]
    assert len(approval["action"]["description"]) <= 900


def test_repeat_request_reuses_pending_grant_and_does_not_spam_phone(notifier):
    make_item()
    a = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    b = vault.vault_request_read("github", "need it again", client="claude", wait_seconds=0)
    assert a["approval_id"] == b["approval_id"] and len(notifier.approvals()) == 1
    other = vault.vault_request_read("github", "me too", client="other", wait_seconds=0)
    assert other["approval_id"] != a["approval_id"] and len(notifier.approvals()) == 2


def test_pending_cap_per_client(notifier):
    for i in range(vault.MAX_PENDING_PER_CLIENT):
        make_item(f"item-{i}")
        vault.vault_request_read(f"item-{i}", "r", client="claude", wait_seconds=0)
    make_item("one-more")
    with pytest.raises(vault.VaultError, match="Too many"):
        vault.vault_request_read("one-more", "r", client="claude", wait_seconds=0)


def test_deleting_item_removes_its_grants(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    vault.vault_delete("github", client="claude")
    with pytest.raises(vault.VaultError):
        vault.vault_claim(first["approval_id"], client="claude")
    assert db_conn.execute("SELECT count(*) AS n FROM vault_grants").fetchone()["n"] == 0


# --------------------------------------------------------------------------- security fixes


def test_decide_on_an_already_decided_grant_writes_no_audit_row(notifier, db_conn):
    make_item()
    first = vault.vault_request_read("github", "need it", client="claude", wait_seconds=0)
    gid = first["approval_id"]
    vault._decide(gid, "denied", "claude", answered_at=None)
    before = len(audit(db_conn, grant_id=gid))
    db_conn.rollback()
    # Another caller already decided it: a late "expired" must leave no trace.
    vault._decide(gid, "expired", "claude", answered_at=None)
    vault._decide(gid, "approved", "claude", answered_at=None)
    db_conn.rollback()
    assert len(audit(db_conn, grant_id=gid)) == before
    assert grant(db_conn, gid)["status"] == "denied"
    assert not [r for r in audit(db_conn, grant_id=gid) if r["action"] == "expired"]


def test_master_key_creation_is_atomic_and_leaves_no_temp_files(notifier, tmp_path):
    path = tmp_path / "keys" / "vault.key"
    key = vault._master_key()
    assert len(key) == 32 and path.read_bytes() == key
    assert [p.name for p in path.parent.iterdir()] == ["vault.key"]


def test_master_key_creation_race_uses_the_winners_key(notifier, tmp_path, monkeypatch):
    path = tmp_path / "keys" / "vault.key"
    winner = b"\x07" * 32
    real_link = os.link

    def racing_link(src, dst, **kw):
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, winner)
        os.close(fd)
        return real_link(src, dst, **kw)  # raises FileExistsError

    monkeypatch.setattr(vault.os, "link", racing_link)
    assert vault._master_key() == winner
    assert [p.name for p in path.parent.iterdir()] == ["vault.key"]
