import { useEffect, useRef, useState, type FormEvent } from 'react'
import { api, type VaultItem, type VaultReadResult, type VaultSecret } from '../api'
import { Empty, ErrorNotice, formatDate, useLoader } from '../ui'

const CATEGORIES = ['password', 'api_key', 'account', 'document', 'note', 'other']
const CATEGORY_LABEL: Record<string, string> = {
  password: 'Password',
  api_key: 'API key',
  account: 'Account',
  document: 'Document',
  note: 'Note',
  other: 'Other',
}
const REVEAL_SECONDS = 30

function AddSecret({ onSaved }: { onSaved: () => void }) {
  const [label, setLabel] = useState('')
  const [value, setValue] = useState('')
  const [category, setCategory] = useState('password')
  const [username, setUsername] = useState('')
  const [url, setUrl] = useState('')
  const [notes, setNotes] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!label.trim() || !value || busy) return
    setBusy(true)
    setError(null)
    try {
      await api.vaultSet({
        label: label.trim(),
        value,
        category,
        username: username.trim() || undefined,
        url: url.trim() || undefined,
        notes: notes.trim() || undefined,
      })
      setLabel('')
      setValue('')
      setUsername('')
      setUrl('')
      setNotes('')
      onSaved()
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="panel stack" onSubmit={submit} autoComplete="off">
      <div className="row">
        <label className="field grow">
          Name (visible to agents)
          <input className="input" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="GitHub recovery codes" />
        </label>
        <label className="field">
          Type
          <select className="input" value={category} onChange={(e) => setCategory(e.target.value)}>
            {CATEGORIES.map((c) => (
              <option key={c} value={c}>
                {CATEGORY_LABEL[c]}
              </option>
            ))}
          </select>
        </label>
      </div>
      <label className="field">
        Secret (encrypted, never shown in search)
        <textarea className="input" value={value} onChange={(e) => setValue(e.target.value)} rows={2} spellCheck={false} />
      </label>
      <div className="row">
        <label className="field grow">
          Username (optional)
          <input className="input" value={username} onChange={(e) => setUsername(e.target.value)} />
        </label>
        <label className="field grow">
          Website (optional)
          <input className="input" value={url} onChange={(e) => setUrl(e.target.value)} />
        </label>
      </div>
      <label className="field">
        Notes (optional, also encrypted)
        <input className="input" value={notes} onChange={(e) => setNotes(e.target.value)} />
      </label>
      <ErrorNotice error={error} />
      <div>
        <button className="btn primary" type="submit" disabled={!label.trim() || !value || busy}>
          {busy ? 'Encrypting…' : 'Save to vault'}
        </button>
      </div>
    </form>
  )
}

function Revealed({ secret, onHide }: { secret: VaultSecret; onHide: () => void }) {
  const [left, setLeft] = useState(REVEAL_SECONDS)
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    const id = setInterval(() => setLeft((s) => s - 1), 1000)
    return () => clearInterval(id)
  }, [])

  useEffect(() => {
    if (left <= 0) onHide()
  }, [left, onHide])

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(secret.value)
      setCopied(true)
    } catch {
      setCopied(false)
    }
  }

  return (
    <div className="panel stack" style={{ marginTop: '0.75rem' }}>
      <div className="secret">{secret.value}</div>
      {(secret.username || secret.url || secret.notes) && (
        <div className="meta">
          {secret.username && <span>User {secret.username}</span>}
          {secret.url && <span>{secret.url}</span>}
          {secret.notes && <span>{secret.notes}</span>}
        </div>
      )}
      <div className="row" style={{ alignItems: 'center' }}>
        <button className="btn" onClick={copy}>
          {copied ? 'Copied' : 'Copy'}
        </button>
        <button className="btn quiet" onClick={onHide}>
          Hide now
        </button>
        <span className="muted">Hides in {left}s</span>
      </div>
    </div>
  )
}

function VaultRow({ item, onChanged }: { item: VaultItem; onChanged: () => void }) {
  const [state, setState] = useState<'idle' | 'asking' | 'pending' | 'shown' | 'confirm-delete'>('idle')
  const [result, setResult] = useState<VaultReadResult | null>(null)
  const [error, setError] = useState<unknown>(null)
  const poll = useRef<number | null>(null)

  const stopPolling = () => {
    if (poll.current) window.clearInterval(poll.current)
    poll.current = null
  }
  useEffect(() => stopPolling, [])

  const handle = (r: VaultReadResult) => {
    setResult(r)
    if (r.status === 'approved' && r.value) {
      stopPolling()
      setState('shown')
    } else if (r.status === 'pending') {
      setState('pending')
    } else {
      stopPolling()
      setState('idle')
      setError(new Error(r.status === 'denied' ? 'You denied this request on your phone.' : 'The approval request expired. Ask again.'))
    }
  }

  const reveal = async () => {
    setError(null)
    setState('asking')
    try {
      const r = await api.vaultReveal(item.label, 'Viewed in the GigaMind dashboard')
      handle(r)
      if (r.status === 'pending' && r.approval_id) {
        const id = r.approval_id
        poll.current = window.setInterval(async () => {
          try {
            handle(await api.vaultClaim(id))
          } catch (e) {
            stopPolling()
            setState('idle')
            setError(e)
          }
        }, 3000)
      }
    } catch (e) {
      setState('idle')
      setError(e)
    }
  }

  const remove = async () => {
    setError(null)
    try {
      await api.vaultDelete(item.label)
      onChanged()
    } catch (e) {
      setError(e)
      setState('idle')
    }
  }

  return (
    <div style={{ padding: '0.85rem 0.25rem' }}>
      <div className="memory-row" style={{ padding: 0 }}>
        <div>
          <p style={{ fontWeight: 600 }}>{item.label}</p>
          <span className="meta">
            <span>{CATEGORY_LABEL[item.category] ?? item.category}</span>
            <span>Updated {formatDate(item.updated_at)}</span>
          </span>
        </div>
        <div className="row-actions">
          {state === 'confirm-delete' ? (
            <>
              <button className="btn quiet danger" onClick={remove}>
                Delete for good
              </button>
              <button className="btn quiet" onClick={() => setState('idle')}>
                Keep
              </button>
            </>
          ) : (
            <>
              <button className="btn" disabled={state === 'asking' || state === 'pending' || state === 'shown'} onClick={reveal}>
                Reveal
              </button>
              <button className="btn quiet danger" onClick={() => setState('confirm-delete')}>
                Delete
              </button>
            </>
          )}
        </div>
      </div>
      {state === 'asking' && <p className="muted">Sending an approval request to your phone…</p>}
      {state === 'pending' && (
        <div className="notice" role="status">
          <span>
            <span className="pending-dot" aria-hidden />
            Approve this read on your phone. It expires in 5 minutes.
          </span>
          <button
            className="btn quiet"
            onClick={() => {
              stopPolling()
              setState('idle')
            }}
          >
            Cancel
          </button>
        </div>
      )}
      {state === 'shown' && result?.value && (
        <Revealed
          secret={result.value}
          onHide={() => {
            setResult(null)
            setState('idle')
          }}
        />
      )}
      <ErrorNotice error={error} />
    </div>
  )
}

export function VaultView({ onChanged }: { onChanged: () => void }) {
  const [adding, setAdding] = useState(false)
  const list = useLoader((s) => api.vault(s), [])
  const refresh = () => {
    list.reload()
    onChanged()
  }

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Vault</h1>
          <p className="lede">
            Passwords and other sensitive things. Agents can see the names below, never the contents. Every read, including
            yours here, needs your approval on your phone.
          </p>
        </div>
        <button className="btn primary" onClick={() => setAdding((a) => !a)}>
          {adding ? 'Close' : 'Add a secret'}
        </button>
      </div>
      {adding && (
        <AddSecret
          onSaved={() => {
            setAdding(false)
            refresh()
          }}
        />
      )}
      <ErrorNotice error={list.error} onRetry={list.reload} />
      {list.loading && !list.data && <p className="muted">Loading vault…</p>}
      {list.data && list.data.length === 0 && (
        <Empty>The vault is empty. Add a secret here, or tell an agent "save this in my GigaMind vault".</Empty>
      )}
      {list.data && list.data.length > 0 && (
        <ul className="ruled">
          {list.data.map((item) => (
            <li key={item.id}>
              <VaultRow item={item} onChanged={refresh} />
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
