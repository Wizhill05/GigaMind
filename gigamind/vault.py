"""Vault: encrypted secrets that are only ever released after phone approval.

Design (see docs/v2-spec.md, "Section (c): vault"):

* Each item is AES-256-GCM encrypted. The per-item key is
  ``HKDF-SHA256(master_key, salt=item_id, info=<key version>)`` and the AAD is
  ``f"{id}:{label}:{key_version}"``, so a ciphertext cannot be moved to another
  row, label or key version without failing authentication.
* The 32-byte master key lives only in a mode-0600 file
  (``settings.vault_key_file``). It is created on first use and is never
  written to Postgres, R2 or logs.
* A read creates a grant and sends an ``approval`` notification to Aryan's
  phone through the vm-dashboard Producer API. The grant is single use, bound
  to the requesting client, must be approved within 5 minutes and claimed
  within 2 minutes of approval.
* Every action is written to ``vault_audit``. Plaintext never reaches the
  audit table, the notification service, ``activity`` or the logs.
* Nothing in this module touches embeddings or full-text indexes, and no other
  module should import it for search purposes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from gigamind import config, db

log = logging.getLogger("gigamind.vault")

CURRENT_KEY_VERSION = 1
APPROVAL_WINDOW_SECONDS = 300  # 5 minutes to approve on the phone
CLAIM_WINDOW_SECONDS = 120  # 2 minutes from approval to claim
MAX_PENDING_PER_CLIENT = 5
DEFAULT_WAIT_SECONDS = 25  # how long vault_request_read waits for the phone by default
CATEGORIES = ("password", "api_key", "account", "document", "note", "other")
MAX_VALUE_CHARS = 100_000
MAX_FIELD_CHARS = 10_000
_LABEL_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,120}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class VaultError(RuntimeError):
    """Expected, user-presentable vault failure (no secrets in the message)."""


class VaultNotFound(VaultError):
    pass


class VaultKeyError(VaultError):
    pass


class NotificationError(RuntimeError):
    pass


# --------------------------------------------------------------------------- crypto


def _key_path() -> Path:
    return Path(config.settings.vault_key_file).expanduser()


def _vault_has_items() -> bool:
    with db.connect() as conn:
        row = conn.execute("SELECT 1 AS x FROM vault_items LIMIT 1").fetchone()
    return row is not None


def _master_key() -> bytes:
    """Read the 32-byte master key, creating it (0600) on first use."""
    path = _key_path()
    if not path.exists() and not path.is_symlink():
        if _vault_has_items():
            raise VaultKeyError(
                "The vault master key file is missing but the vault already has items. "
                "Restore the key file; refusing to create a new one."
            )
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            try:
                os.write(fd, secrets.token_bytes(32))
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                # Atomic publish: the key is never visible half-written.
                os.link(tmp, path)
            except FileExistsError:  # lost a creation race; use the winner's key
                pass
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise VaultKeyError(f"Cannot open the vault master key file: {exc.strerror}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise VaultKeyError("The vault master key path is not a regular file.")
        if st.st_mode & 0o077:
            raise VaultKeyError(
                "The vault master key file must not be accessible to group or others "
                "(expected mode 0600)."
            )
        if st.st_uid != os.getuid():
            raise VaultKeyError("The vault master key file is owned by another user.")
        data = os.read(fd, 65)
    finally:
        os.close(fd)
    if len(data) != 32:
        raise VaultKeyError("The vault master key file must contain exactly 32 bytes.")
    return data


def _item_key(master: bytes, item_id: str, key_version: int) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=item_id.encode("utf-8"),
        info=f"gigamind-vault-item-v{key_version}".encode("ascii"),
    ).derive(master)


def _aad(item_id: str, label: str, key_version: int) -> bytes:
    return f"{item_id}:{label}:{key_version}".encode("utf-8")


def encrypt_payload(
    item_id: str, label: str, key_version: int, payload: dict[str, Any]
) -> tuple[bytes, bytes]:
    """Return ``(nonce, ciphertext)`` for the JSON payload."""
    key = _item_key(_master_key(), item_id, key_version)
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return nonce, AESGCM(key).encrypt(nonce, plaintext, _aad(item_id, label, key_version))


def decrypt_payload(
    item_id: str,
    label: str,
    key_version: int,
    nonce: bytes,
    ciphertext: bytes,
) -> dict[str, Any]:
    key = _item_key(_master_key(), item_id, key_version)
    try:
        plaintext = AESGCM(key).decrypt(
            bytes(nonce), bytes(ciphertext), _aad(item_id, label, key_version)
        )
    except InvalidTag as exc:
        raise VaultError(
            "Could not decrypt this item: it failed authentication (wrong key or tampered data)."
        ) from exc
    data = json.loads(plaintext.decode("utf-8"))
    return {
        "value": data.get("value"),
        "username": data.get("username"),
        "url": data.get("url"),
        "notes": data.get("notes"),
    }


# --------------------------------------------------------------------------- notifications
# Mirrors vm-dashboard/src/notification-client.js: POST /notifications creates a
# record (HTTP 202), GET /notifications/{id}?waitMs=N long-polls (N <= 25000).


def _notifications_base() -> str:
    raw = (config.settings.vm_notifications_url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise NotificationError("VM_NOTIFICATIONS_URL must be an http(s) URL")
    if parsed.username or parsed.password:
        raise NotificationError("VM_NOTIFICATIONS_URL must not contain credentials")
    return raw.rstrip("/")


def _http_client(timeout: float) -> httpx.Client:
    """Factory for the notification HTTP client (tests substitute a mock transport)."""
    return httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)


def _notify_request(
    method: str,
    path: str,
    *,
    body: dict | None = None,
    timeout: float = 15.0,
) -> dict:
    token = (config.settings.vm_notifications_token or "").strip()
    if not token:
        raise NotificationError("VM_NOTIFICATIONS_TOKEN is not configured")
    url = _notifications_base() + path
    headers = {"Authorization": f"Bearer {token}"}
    try:
        with _http_client(timeout) as client:
            if body is not None:
                response = client.request(method, url, json=body, headers=headers)
            else:
                response = client.request(method, url, headers=headers)
    except httpx.HTTPError as exc:
        raise NotificationError(
            f"Notification service unreachable: {type(exc).__name__}"
        ) from None
    if 300 <= response.status_code < 400:
        raise NotificationError("Notification service sent a redirect; refusing to follow")
    if response.status_code >= 400:
        raise NotificationError(f"Notification service returned HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise NotificationError("Notification service returned a non-JSON response") from None
    if not isinstance(data, dict):
        raise NotificationError("Notification service returned an unexpected response")
    return data


def _post_notification(payload: dict) -> dict:
    return _notify_request("POST", "/notifications", body=payload)


def _get_notification(notification_id: str, wait_ms: int = 0) -> dict:
    wait_ms = max(0, min(25_000, int(wait_ms)))
    path = f"/notifications/{quote(notification_id, safe='')}?waitMs={wait_ms}"
    return _notify_request("GET", path, timeout=max(15.0, wait_ms / 1000 + 5.0))


def _cancel_notification(notification_id: str) -> None:
    try:
        _notify_request("POST", f"/notifications/{quote(notification_id, safe='')}/cancel", body={})
    except NotificationError:
        pass


def _clean(text: Any, limit: int) -> str:
    """Single-line, control-free, truncated text for display on the phone."""
    out = _CTRL_RE.sub(" ", str(text or "")).strip()
    return out if len(out) <= limit else out[: limit - 1] + "…"


def _notify_passive(title: str, body: str) -> None:
    """Best-effort informational notification; failures never break the vault."""
    try:
        _post_notification(
            {
                "kind": "notification",
                "title": _clean(title, 150),
                "body": _clean(body, 500),
                "priority": "low",
            }
        )
    except Exception as exc:  # noqa: BLE001 - notification is advisory only
        log.warning("vault passive notification failed: %s", type(exc).__name__)


# --------------------------------------------------------------------------- helpers


def _validate_label(label: Any) -> str:
    if not isinstance(label, str) or not _LABEL_RE.match(label.strip()):
        raise VaultError("Label must be 1-120 characters without control characters.")
    return label.strip()


def _audit(
    conn,
    action: str,
    client: str,
    *,
    item_id: str | None = None,
    label: str | None = None,
    reason: str | None = None,
    grant_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO vault_audit (vault_item_id, label, client, action, reason, grant_id) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (item_id, label, client, action, _clean(reason, 300) if reason else None, grant_id),
    )


def _meta(row: dict) -> dict:
    return {
        "id": row["id"],
        "label": row["label"],
        "category": row["category"],
        "updated_at": row["updated_at"],
    }


def _item_by_label(conn, label: str) -> dict | None:
    return conn.execute("SELECT * FROM vault_items WHERE label = %s", (label,)).fetchone()


# --------------------------------------------------------------------------- items


def vault_set(
    label: str,
    value: str,
    *,
    client: str,
    category: str = "other",
    username: str | None = None,
    url: str | None = None,
    notes: str | None = None,
) -> dict:
    """Create or replace the item with this label. Returns metadata only."""
    label = _validate_label(label)
    if not isinstance(value, str) or not value:
        raise VaultError("A non-empty value is required.")
    if len(value) > MAX_VALUE_CHARS:
        raise VaultError("Value is too large.")
    category = category or "other"
    if category not in CATEGORIES:
        raise VaultError(f"Category must be one of: {', '.join(CATEGORIES)}.")
    for name, field in (("username", username), ("url", url), ("notes", notes)):
        if field is not None and (not isinstance(field, str) or len(field) > MAX_FIELD_CHARS):
            raise VaultError(f"{name} must be a string of at most {MAX_FIELD_CHARS} characters.")
    payload = {"value": value, "username": username, "url": url, "notes": notes}

    for _attempt in range(3):
        with db.connect() as conn:
            existing = conn.execute(
                "SELECT id, key_version FROM vault_items WHERE label = %s FOR UPDATE",
                (label,),
            ).fetchone()
            if existing is not None:
                item_id, version = existing["id"], existing["key_version"]
                nonce, ciphertext = encrypt_payload(item_id, label, version, payload)
                row = conn.execute(
                    "UPDATE vault_items SET ciphertext = %s, nonce = %s, category = %s, "
                    "updated_at = now() WHERE id = %s RETURNING *",
                    (ciphertext, nonce, category, item_id),
                ).fetchone()
            else:
                item_id, version = db.new_id("vlt"), CURRENT_KEY_VERSION
                nonce, ciphertext = encrypt_payload(item_id, label, version, payload)
                row = conn.execute(
                    "INSERT INTO vault_items (id, label, category, ciphertext, nonce, key_version) "
                    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (label) DO NOTHING RETURNING *",
                    (item_id, label, category, ciphertext, nonce, version),
                ).fetchone()
                if row is None:  # concurrent insert won; retry as an update
                    conn.rollback()
                    continue
            _audit(conn, "set", client, item_id=item_id, label=label)
            conn.commit()
            meta = _meta(row)
            break
    else:  # pragma: no cover - three consecutive races
        raise VaultError("Could not store the item; please retry.")
    _notify_passive("Vault updated", f"{client} stored '{label}' ({category}) in your vault.")
    return meta


def vault_list(client: str | None = None) -> list[dict]:
    """Labels and categories only; never any secret material."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, label, category, updated_at FROM vault_items ORDER BY label"
        ).fetchall()
        _audit(conn, "list", client or "system")
        conn.commit()
    return [_meta(r) for r in rows]


def vault_delete(label: str, *, client: str) -> dict:
    label = _validate_label(label)
    with db.connect() as conn:
        row = conn.execute(
            "DELETE FROM vault_items WHERE label = %s RETURNING id", (label,)
        ).fetchone()
        if row is None:
            conn.rollback()
            raise VaultNotFound(f"No vault item labelled '{label}'.")
        _audit(conn, "delete", client, item_id=row["id"], label=label)
        conn.commit()
    _notify_passive("Vault item deleted", f"{client} deleted '{label}' from your vault.")
    return {"deleted": True, "label": label}


# --------------------------------------------------------------------------- grants


def _grant(conn, grant_id: str) -> dict | None:
    return conn.execute("SELECT * FROM vault_grants WHERE id = %s", (grant_id,)).fetchone()


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _answered_at(record: dict) -> datetime | None:
    response = record.get("response") if isinstance(record.get("response"), dict) else {}
    for source in (response, record):
        for key in ("answeredAt", "respondedAt", "answered_at"):
            parsed = _parse_time(source.get(key))
            if parsed is not None:
                return parsed
    return None


def _decide(grant_id: str, new_status: str, client: str, *, answered_at: datetime | None) -> None:
    """Move a pending grant to a terminal-ish status exactly once, with an audit row."""
    with db.connect() as conn:
        grant = _grant(conn, grant_id)
        if grant is None or grant["status"] != "pending":
            conn.rollback()
            return
        item = conn.execute(
            "SELECT label FROM vault_items WHERE id = %s", (grant["vault_item_id"],)
        ).fetchone()
        changed = False
        if new_status == "approved":
            # The approval has to have happened inside the 5-minute window. If the
            # notification service gives no answer time, observation time is the proof.
            row = conn.execute(
                "UPDATE vault_grants SET status = 'approved', "
                "decided_at = COALESCE(%s::timestamptz, now()) "
                "WHERE id = %s AND status = 'pending' "
                "AND COALESCE(%s::timestamptz, now()) <= expires_at RETURNING id",
                (answered_at, grant_id, answered_at),
            ).fetchone()
            if row is not None:
                changed = True
            else:
                new_status = "expired"
        if new_status != "approved":
            cur = conn.execute(
                "UPDATE vault_grants SET status = %s, decided_at = now() "
                "WHERE id = %s AND status = 'pending'",
                (new_status, grant_id),
            )
            changed = cur.rowcount > 0
        if changed:
            _audit(
                conn,
                new_status,
                grant["client"],
                item_id=grant["vault_item_id"],
                label=item["label"] if item else None,
                grant_id=grant_id,
            )
        conn.commit()


def _sync_grant(grant_id: str, *, wait_ms: int = 0) -> dict:
    """Bring a pending grant up to date with the phone's answer. Returns the fresh row."""
    with db.connect() as conn:
        grant = _grant(conn, grant_id)
        if grant is None:
            raise VaultNotFound("Unknown approval id.")
        if grant["status"] != "pending":
            return grant
        expired = conn.execute(
            "SELECT now() > %s AS expired", (grant["expires_at"],)
        ).fetchone()["expired"]
    record = None
    if grant["notification_ref"]:
        try:
            # Even past the deadline, an approval given inside the window still counts
            # (``_decide`` checks the answer time against ``expires_at``).
            record = _get_notification(grant["notification_ref"], 0 if expired else wait_ms)
        except NotificationError as exc:
            log.warning("vault approval poll failed: %s", exc)
    status = record.get("status") if record else None
    if status == "answered":
        response = record.get("response")
        value = response.get("value") if isinstance(response, dict) else response
        _decide(
            grant_id,
            "approved" if value is True else "denied",
            grant["client"],
            answered_at=_answered_at(record) if value is True else None,
        )
    elif status == "cancelled":
        _decide(grant_id, "denied", grant["client"], answered_at=None)
    elif status == "expired" or expired:
        _decide(grant_id, "expired", grant["client"], answered_at=None)
        if expired and grant["notification_ref"] and status != "expired":
            _cancel_notification(grant["notification_ref"])
    with db.connect() as conn:
        return _grant(conn, grant_id)


def _consume(grant_id: str, client: str) -> dict:
    """Atomically spend an approved grant for ``client`` and return the decrypted item.

    Raises ``VaultError`` when the grant cannot be spent (wrong client, not approved,
    outside the claim window, already used).
    """
    with db.connect() as conn:
        row = conn.execute(
            "UPDATE vault_grants SET status = 'consumed', consumed_at = now() "
            "WHERE id = %s AND client = %s AND status = 'approved' "
            "AND decided_at > now() - make_interval(secs => %s) RETURNING vault_item_id",
            (grant_id, client, CLAIM_WINDOW_SECONDS),
        ).fetchone()
        if row is None:
            grant = _grant(conn, grant_id)
            if grant is not None and grant["client"] == client and grant["status"] == "approved":
                # Approved but the claim window has lapsed.
                conn.execute(
                    "UPDATE vault_grants SET status = 'expired' WHERE id = %s AND status = 'approved'",
                    (grant_id,),
                )
                _audit(
                    conn,
                    "expired",
                    client,
                    item_id=grant["vault_item_id"],
                    grant_id=grant_id,
                    reason="claim window elapsed",
                )
                conn.commit()
                raise VaultError("This approval was not claimed within 2 minutes and has expired.")
            _audit(
                conn,
                "claim_rejected",
                client,
                item_id=grant["vault_item_id"] if grant else None,
                grant_id=grant_id,
                reason="unknown, foreign, unapproved or already used grant",
            )
            conn.commit()
            raise VaultError(
                "That approval cannot be claimed (unknown, belongs to another client, "
                "not approved, or already used)."
            )
        item = conn.execute(
            "SELECT * FROM vault_items WHERE id = %s", (row["vault_item_id"],)
        ).fetchone()
        _audit(
            conn,
            "claimed",
            client,
            item_id=item["id"] if item else row["vault_item_id"],
            label=item["label"] if item else None,
            grant_id=grant_id,
        )
        conn.commit()
    if item is None:
        raise VaultNotFound("The item no longer exists.")
    try:
        value = decrypt_payload(
            item["id"], item["label"], item["key_version"], item["nonce"], item["ciphertext"]
        )
    except VaultError:
        with db.connect() as conn:
            _audit(
                conn,
                "claim_failed",
                client,
                item_id=item["id"],
                label=item["label"],
                grant_id=grant_id,
                reason="decryption failed",
            )
            conn.commit()
        raise
    return {"status": "approved", "approval_id": grant_id, "label": item["label"], "value": value}


def _status_result(grant: dict) -> dict:
    result = {"status": grant["status"], "approval_id": grant["id"]}
    if grant["status"] == "pending":
        result["expires_at"] = grant["expires_at"].isoformat()
        result["message"] = (
            "Waiting for Aryan to approve on his phone. Call vault_claim with this "
            "approval_id once he has approved (within 2 minutes of approval)."
        )
    return result


def vault_request_read(
    label: str, reason: str, *, client: str, wait_seconds: float | None = None
) -> dict:
    """Ask Aryan's phone to approve a read, wait up to ``wait_seconds`` for the answer.

    Approved within the wait: the grant is consumed and the value returned. Otherwise
    ``{"status": "pending"|"denied"|"expired", "approval_id"}``.
    """
    label = _validate_label(label)
    reason = _clean(reason, 300)
    if wait_seconds is None:
        wait_seconds = DEFAULT_WAIT_SECONDS
    if not reason:
        raise VaultError("A reason is required so Aryan knows why the secret is needed.")

    with db.connect() as conn:
        item = _item_by_label(conn, label)
        if item is None:
            _audit(conn, "request", client, label=label, reason="unknown label")
            conn.commit()
            raise VaultNotFound(f"No vault item labelled '{label}'.")
        # Reuse a live pending request from the same client instead of spamming the phone.
        grant = conn.execute(
            "SELECT * FROM vault_grants WHERE vault_item_id = %s AND client = %s "
            "AND status = 'pending' AND expires_at > now() ORDER BY created_at DESC LIMIT 1",
            (item["id"], client),
        ).fetchone()
        if grant is None:
            pending = conn.execute(
                "SELECT count(*) AS n FROM vault_grants WHERE client = %s "
                "AND status = 'pending' AND expires_at > now()",
                (client,),
            ).fetchone()["n"]
            if pending >= MAX_PENDING_PER_CLIENT:
                raise VaultError("Too many approvals are already waiting for this client.")
            grant = conn.execute(
                "INSERT INTO vault_grants (id, vault_item_id, client, reason, status, expires_at) "
                "VALUES (%s, %s, %s, %s, 'pending', now() + make_interval(secs => %s)) RETURNING *",
                (db.new_id("vgr"), item["id"], client, reason, APPROVAL_WINDOW_SECONDS),
            ).fetchone()
            _audit(
                conn,
                "request",
                client,
                item_id=item["id"],
                label=label,
                reason=reason,
                grant_id=grant["id"],
            )
            conn.commit()
            is_new = True
        else:
            conn.rollback()
            is_new = False

    if is_new:
        description = _clean(
            f"Reveal vault item '{label}' to {client}. Reason given by the client: {reason}", 900
        )
        try:
            created = _post_notification(
                {
                    "kind": "approval",
                    "title": _clean(f"Vault read: {label}", 150),
                    "body": _clean(f"{client} asks to read '{label}'. Reason: {reason}", 600),
                    "priority": "high",
                    "action": {"description": description},
                    "expiresAt": grant["expires_at"].astimezone(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%S.%fZ"
                    ),
                    "dedupeKey": grant["id"],
                    "context": {"grant_id": grant["id"], "client": client, "label": label},
                }
            )
            notification_id = created.get("id")
            if not isinstance(notification_id, str) or not notification_id:
                raise NotificationError("Notification service returned no id")
        except (NotificationError, ValueError) as exc:
            _decide(grant["id"], "expired", client, answered_at=None)
            log.warning("vault approval request could not be sent: %s", exc)
            raise VaultError(
                "Could not reach Aryan's phone for approval, so nothing was revealed."
            ) from None
        with db.connect() as conn:
            conn.execute(
                "UPDATE vault_grants SET notification_ref = %s WHERE id = %s",
                (notification_id, grant["id"]),
            )
            conn.commit()

    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        remaining = deadline - time.monotonic()
        current = _sync_grant(grant["id"], wait_ms=int(max(0.0, remaining) * 1000))
        if current["status"] == "approved":
            return _consume(grant["id"], client)
        if current["status"] != "pending":
            return _status_result(current)
        if time.monotonic() >= deadline:
            return _status_result(current)
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


def vault_claim(approval_id: str, *, client: str) -> dict:
    """Claim an approved grant. Same client only, once only, within 2 minutes of approval."""
    if not isinstance(approval_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", approval_id):
        raise VaultError("Invalid approval id.")
    with db.connect() as conn:
        grant = _grant(conn, approval_id)
    if grant is None or grant["client"] != client:
        # Same answer for "unknown" and "someone else's" so ids cannot be probed.
        with db.connect() as conn:
            _audit(
                conn,
                "claim_rejected",
                client,
                item_id=grant["vault_item_id"] if grant else None,
                grant_id=approval_id,
                reason="unknown or foreign grant",
            )
            conn.commit()
        raise VaultError(
            "That approval cannot be claimed (unknown, belongs to another client, "
            "not approved, or already used)."
        )
    grant = _sync_grant(approval_id)
    if grant["status"] in ("approved", "consumed"):
        return _consume(approval_id, client)  # a consumed grant raises (and is audited)
    return _status_result(grant)
