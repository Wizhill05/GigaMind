import { useState, type FormEvent } from 'react'
import { api, type Overview } from '../api'
import { Empty, ErrorNotice, formatTime, useLoader } from '../ui'

const MCP_URL = `${window.location.origin}/mcp`

const AGENT_SNIPPET = `GigaMind is my personal memory (MCP server "gigamind").
- When I ask about me, my projects, past work, decisions or preferences and you
  don't already have the answer, call gigamind.search first and answer from it.
  Use get_chat to read a saved chat in full.
- Save this conversation only when I say so: call gigamind.save_chat with
  t3_thread_id set to $T3CODE_THREAD_ID (or run: gigamind save-thread).
- Store something in my vault only when I ask. Vault reads need my phone approval.`

const ACTION_LABEL: Record<string, string> = {
  search: 'Searched',
  get_chat: 'Read a chat',
  get_media: 'Opened a file',
  about_me: 'Read About me',
  remember: 'Saved a memory',
  forget: 'Forgot a memory',
  save_chat: 'Saved a chat',
  vault_list: 'Listed vault names',
  vault_set: 'Stored a secret',
  vault_request_read: 'Asked to read a secret',
  vault_claim: 'Read a secret',
}

function describe(detail: Record<string, unknown>) {
  const q = detail.query ?? detail.label ?? detail.title ?? detail.chat_id ?? detail.memory_id
  return typeof q === 'string' ? q : ''
}

function CopyBlock({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <div className="stack" style={{ gap: '0.4rem' }}>
      <pre className="token">{text}</pre>
      <div>
        <button
          className="btn"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(text)
              setCopied(true)
            } catch {
              setCopied(false)
            }
          }}
        >
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
    </div>
  )
}

export function ConnectionsView({ overview, onChanged }: { overview: Overview | null; onChanged: () => void }) {
  const clients = useLoader((s) => api.clients(s), [])
  const [name, setName] = useState('')
  const [canWrite, setCanWrite] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [created, setCreated] = useState<{ name: string; token: string } | null>(null)
  const [revokeError, setRevokeError] = useState<unknown>(null)

  const create = async (e: FormEvent) => {
    e.preventDefault()
    if (!name.trim() || busy) return
    setBusy(true)
    setError(null)
    try {
      const r = await api.createClient(name.trim(), canWrite)
      setCreated({ name: r.client.name, token: r.token })
      setName('')
      clients.reload()
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  const revoke = async (id: string) => {
    setRevokeError(null)
    try {
      await api.revokeClient(id)
      clients.reload()
      onChanged()
    } catch (e) {
      setRevokeError(e)
    }
  }

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Connections</h1>
          <p className="lede">How your agents and chatbots reach GigaMind, and what they've done with it.</p>
        </div>
      </div>

      <h2>Connect an agent</h2>
      <p className="muted" style={{ maxWidth: '64ch' }}>
        Claude, ChatGPT and Gemini connectors: add a custom MCP connector with this URL. They sign in with your passphrase.
        Local agents (T3, Claude Code, Codex): use the same URL with a key from below as a Bearer token.
      </p>
      <CopyBlock text={MCP_URL} />
      <p className="muted" style={{ maxWidth: '64ch', marginTop: '1.25rem' }}>
        Add this to an agent's instructions so it checks GigaMind when it lacks context:
      </p>
      <CopyBlock text={AGENT_SNIPPET} />

      <h2>Keys</h2>
      <form className="row" onSubmit={create} style={{ marginBottom: '1rem' }}>
        <label className="field grow">
          Agent name
          <input className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder="claude-code" />
        </label>
        <label className="row" style={{ gap: '0.4rem', alignItems: 'center', paddingBottom: '0.5rem' }}>
          <input type="checkbox" checked={canWrite} onChange={(e) => setCanWrite(e.target.checked)} />
          Can save memories and chats
        </label>
        <button className="btn primary" type="submit" disabled={!name.trim() || busy}>
          {busy ? 'Creating…' : 'Create key'}
        </button>
      </form>
      <ErrorNotice error={error} />
      {created && (
        <div className="panel stack">
          <strong>Key for {created.name}</strong>
          <p className="muted" style={{ margin: 0 }}>
            Copy it now. GigaMind stores only a hash, so it can't show this key again.
          </p>
          <CopyBlock text={created.token} />
          <div>
            <button className="btn quiet" onClick={() => setCreated(null)} style={{ paddingInline: 0 }}>
              I've saved it
            </button>
          </div>
        </div>
      )}
      <ErrorNotice error={clients.error} onRetry={clients.reload} />
      <ErrorNotice error={revokeError} />
      {clients.data && clients.data.length === 0 && <Empty>No agents connected yet.</Empty>}
      {clients.data && clients.data.length > 0 && (
        <div style={{ overflowX: 'auto' }}>
          <table className="plain">
            <thead>
              <tr>
                <th>Agent</th>
                <th>Access</th>
                <th>Last used</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {clients.data.map((c) => (
                <tr key={c.id} style={{ opacity: c.revoked_at ? 0.5 : 1 }}>
                  <td>{c.name}</td>
                  <td>{c.can_write ? 'Read and save' : 'Read only'}</td>
                  <td>{c.last_used_at ? formatTime(c.last_used_at) : 'Never'}</td>
                  <td style={{ textAlign: 'right' }}>
                    {c.revoked_at ? (
                      <span className="muted">Revoked</span>
                    ) : (
                      <button className="btn quiet danger" onClick={() => revoke(c.id)}>
                        Revoke
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <h2>Recent saves</h2>
      {!overview || overview.jobs.length === 0 ? (
        <Empty>No chats saved through agents yet.</Empty>
      ) : (
        <table className="plain">
          <thead>
            <tr>
              <th>When</th>
              <th>Thread</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            {overview.jobs.map((j) => (
              <tr key={j.id}>
                <td>{formatTime(j.created_at)}</td>
                <td>{String(j.payload.thread_id ?? j.payload.t3_thread_id ?? '')}</td>
                <td>{j.status === 'failed' ? <span style={{ color: 'var(--alert)' }}>Failed: {j.error}</span> : j.status}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h2>Activity</h2>
      {!overview || overview.activity.length === 0 ? (
        <Empty>Nothing yet. Once an agent searches or saves, it shows up here.</Empty>
      ) : (
        <div style={{ overflowX: 'auto' }}>
          <table className="plain">
            <thead>
              <tr>
                <th>When</th>
                <th>Agent</th>
                <th>Did</th>
                <th>Detail</th>
              </tr>
            </thead>
            <tbody>
              {overview.activity.map((a) => (
                <tr key={a.id}>
                  <td style={{ whiteSpace: 'nowrap' }}>{formatTime(a.created_at)}</td>
                  <td>{a.client ?? 'Unknown'}</td>
                  <td>{ACTION_LABEL[a.action] ?? a.action}</td>
                  <td className="muted">{describe(a.detail)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
