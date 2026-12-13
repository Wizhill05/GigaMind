import { useState, type FormEvent } from 'react'
import { api, type ChatSummary, type Job } from '../api'
import { navigate } from '../App'
import { Empty, ErrorNotice, formatDate, useDebounced, useLoader } from '../ui'
import { ChatReader } from './ChatReader'

const PAGE = 40
const IMPORTANCE = [
  { key: '', label: 'Any' },
  { key: 'high', label: 'Important' },
  { key: 'medium', label: 'Useful' },
  { key: 'low', label: 'Minor' },
  { key: 'skip', label: 'Not indexed' },
]

function SaveThread({ onQueued }: { onQueued: (job: Job) => void }) {
  const [threadId, setThreadId] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [job, setJob] = useState<Job | null>(null)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!threadId.trim() || busy) return
    setBusy(true)
    setError(null)
    try {
      const j = await api.saveThread(threadId.trim())
      setJob(j)
      setThreadId('')
      onQueued(j)
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="panel stack" onSubmit={submit}>
      <div>
        <strong>Save a T3 thread</strong>
        <p className="muted" style={{ margin: '0.2rem 0 0' }}>
          Agents do this when you tell them to save the chat. You can also paste a thread ID here.
        </p>
      </div>
      <div className="row">
        <label className="field grow">
          Thread ID
          <input className="input" value={threadId} onChange={(e) => setThreadId(e.target.value)} placeholder="58761256-f291-4d25-…" />
        </label>
        <button className="btn primary" type="submit" disabled={!threadId.trim() || busy}>
          {busy ? 'Queuing…' : 'Save thread'}
        </button>
      </div>
      <ErrorNotice error={error} />
      {job && (
        <div className="notice ok" role="status">
          Queued. The summary appears here once it's written, usually within a few minutes.
        </div>
      )}
    </form>
  )
}

export function ChatsView({ chatId, onChanged }: { chatId?: string; onChanged: () => void }) {
  const [project, setProject] = useState('')
  const [importance, setImportance] = useState('')
  const [q, setQ] = useState('')
  const [offset, setOffset] = useState(0)
  const dq = useDebounced(q, 300)
  const dp = useDebounced(project, 300)

  const list = useLoader(
    (s) => api.chats({ project: dp, q: dq, importance, limit: PAGE, offset }, s),
    [dp, dq, importance, offset],
  )
  const total = list.data?.total ?? 0

  const open = (c: ChatSummary) => navigate(`#/chats/${encodeURIComponent(c.id)}`)

  return (
    <div className={`split ${chatId ? 'has-reader' : ''}`}>
      <div className="list-pane">
        <h1>Saved chats</h1>
        <p className="lede" style={{ marginBottom: '1.25rem' }}>
          Detailed summaries of conversations you chose to keep, with their images and files.
        </p>
        <SaveThread onQueued={() => onChanged()} />
        <div className="row" style={{ marginBottom: '1rem' }}>
          <label className="field grow">
            Filter
            <input className="input" value={q} onChange={(e) => { setQ(e.target.value); setOffset(0) }} placeholder="Words in the title" />
          </label>
          <label className="field">
            Project
            <input className="input" value={project} onChange={(e) => { setProject(e.target.value); setOffset(0) }} placeholder="Any" style={{ width: '8rem' }} />
          </label>
        </div>
        <div className="chips" role="group" aria-label="Importance" style={{ marginBottom: '1rem' }}>
          {IMPORTANCE.map((i) => (
            <button key={i.key} className="chip" aria-pressed={importance === i.key} onClick={() => { setImportance(i.key); setOffset(0) }}>
              {i.label}
            </button>
          ))}
        </div>
        <ErrorNotice error={list.error} onRetry={list.reload} />
        {list.loading && !list.data && <p className="muted">Loading chats…</p>}
        {list.data && list.data.items.length === 0 && (
          <Empty>No saved chats match. Tell an agent "save this chat to GigaMind" at the end of a conversation worth keeping.</Empty>
        )}
        {list.data && list.data.items.length > 0 && (
          <>
            <ul className="ruled" style={{ opacity: list.loading ? 0.6 : 1 }}>
              {list.data.items.map((c) => (
                <li key={c.id}>
                  <button className="hit" style={{ gridTemplateColumns: '1fr' }} onClick={() => open(c)} aria-current={c.id === chatId ? 'true' : undefined}>
                    <span>
                      <span className="hit-title">{c.title}</span>
                      <span className="meta" style={{ marginTop: '0.25rem' }}>
                        {c.project && <span>{c.project}</span>}
                        <span>{formatDate(c.date_start ?? c.updated_at)}</span>
                        {c.importance === 'high' && <span>Important</span>}
                        {c.importance === 'skip' && <span>Not indexed</span>}
                      </span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
            <div className="row" style={{ justifyContent: 'space-between', marginTop: '1rem' }}>
              <span className="muted">
                {offset + 1}–{Math.min(offset + PAGE, total)} of {total}
              </span>
              <div className="row">
                <button className="btn" disabled={offset === 0} onClick={() => setOffset((o) => Math.max(0, o - PAGE))}>
                  Previous
                </button>
                <button className="btn" disabled={offset + PAGE >= total} onClick={() => setOffset((o) => o + PAGE)}>
                  Next
                </button>
              </div>
            </div>
          </>
        )}
      </div>
      <div className="reader-pane">
        {chatId ? (
          <ChatReader
            chatId={chatId}
            onClose={() => navigate('#/chats')}
            onArchived={() => {
              list.reload()
              onChanged()
            }}
          />
        ) : (
          <div className="reader">
            <Empty>Choose a chat to read its summary.</Empty>
          </div>
        )}
      </div>
    </div>
  )
}
