import { useState, type FormEvent } from 'react'
import { api, type Memory, type MemoryKind } from '../api'
import { Empty, ErrorNotice, formatDate, KIND_LABEL, useDebounced, useLoader } from '../ui'

const KINDS: MemoryKind[] = ['identity', 'preference', 'fact', 'project', 'decision']
const PAGE = 50

function MemoryForm({
  initial,
  submitLabel,
  onSubmit,
  onCancel,
}: {
  initial?: Partial<Memory>
  submitLabel: string
  onSubmit: (m: { content: string; kind: MemoryKind; project: string | null; pinned: boolean }) => Promise<void>
  onCancel?: () => void
}) {
  const [content, setContent] = useState(initial?.content ?? '')
  const [kind, setKind] = useState<MemoryKind>(initial?.kind ?? 'fact')
  const [project, setProject] = useState(initial?.project ?? '')
  const [pinned, setPinned] = useState(initial?.pinned ?? false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!content.trim() || busy) return
    setBusy(true)
    setError(null)
    try {
      await onSubmit({ content: content.trim(), kind, project: project.trim() || null, pinned })
      if (!initial) {
        setContent('')
        setProject('')
        setPinned(false)
      }
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="stack" onSubmit={submit}>
      <label className="field">
        What should GigaMind remember?
        <textarea
          className="input"
          value={content}
          onChange={(e) => setContent(e.target.value)}
          placeholder="I prefer TypeScript for new web projects."
          rows={3}
        />
      </label>
      <div className="row">
        <label className="field">
          Kind
          <select className="input" value={kind} onChange={(e) => setKind(e.target.value as MemoryKind)}>
            {KINDS.map((k) => (
              <option key={k} value={k}>
                {KIND_LABEL[k]}
              </option>
            ))}
          </select>
        </label>
        <label className="field grow">
          Project (leave empty if it's about you in general)
          <input className="input" value={project} onChange={(e) => setProject(e.target.value)} placeholder="resumer" />
        </label>
        <label className="row" style={{ gap: '0.4rem', alignItems: 'center', paddingBottom: '0.5rem' }}>
          <input type="checkbox" checked={pinned} onChange={(e) => setPinned(e.target.checked)} />
          Pin to "About me"
        </label>
      </div>
      <ErrorNotice error={error} />
      <div className="row">
        <button className="btn primary" type="submit" disabled={!content.trim() || busy}>
          {busy ? 'Saving…' : submitLabel}
        </button>
        {onCancel && (
          <button type="button" className="btn quiet" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
        )}
      </div>
    </form>
  )
}

function MemoryRow({ memory, onChanged }: { memory: Memory; onChanged: () => void }) {
  const [editing, setEditing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    setError(null)
    try {
      await fn()
      onChanged()
    } catch (e) {
      setError(e)
    } finally {
      setBusy(false)
    }
  }

  if (editing) {
    return (
      <div style={{ padding: '0.85rem 0.25rem' }}>
        <MemoryForm
          initial={memory}
          submitLabel="Save changes"
          onCancel={() => setEditing(false)}
          onSubmit={async (m) => {
            await api.updateMemory(memory.id, m)
            setEditing(false)
            onChanged()
          }}
        />
      </div>
    )
  }

  return (
    <div className="memory-row">
      <div>
        <p>{memory.content}</p>
        <span className="meta">
          {memory.pinned && <span className="pin">Pinned</span>}
          <span>{KIND_LABEL[memory.kind]}</span>
          {memory.project && <span>{memory.project}</span>}
          <span>From {memory.source}</span>
          <span>{formatDate(memory.updated_at)}</span>
        </span>
        <ErrorNotice error={error} />
      </div>
      <div className="row-actions">
        <button className="btn quiet" disabled={busy} onClick={() => act(() => api.updateMemory(memory.id, { pinned: !memory.pinned }))}>
          {memory.pinned ? 'Unpin' : 'Pin'}
        </button>
        <button className="btn quiet" disabled={busy} onClick={() => setEditing(true)}>
          Edit
        </button>
        <button className="btn quiet danger" disabled={busy} onClick={() => act(() => api.archiveMemory(memory.id))}>
          Forget
        </button>
      </div>
    </div>
  )
}

export function MemoriesView({ onChanged }: { onChanged: () => void }) {
  const [kind, setKind] = useState('')
  const [project, setProject] = useState('')
  const [q, setQ] = useState('')
  const [offset, setOffset] = useState(0)
  const [adding, setAdding] = useState(false)
  const dq = useDebounced(q, 300)
  const dp = useDebounced(project, 300)

  const about = useLoader((s) => api.memories({ kind: 'identity', limit: 100 }, s), [])
  const list = useLoader((s) => api.memories({ kind, project: dp, q: dq, limit: PAGE, offset }, s), [kind, dp, dq, offset])

  const refresh = () => {
    list.reload()
    about.reload()
    onChanged()
  }

  const total = list.data?.total ?? 0

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Memories</h1>
          <p className="lede">
            Facts your agents can read at any time. Pinned memories and "About me" facts are what an agent sees first when it
            asks who you are.
          </p>
        </div>
        <button className="btn primary" onClick={() => setAdding((a) => !a)}>
          {adding ? 'Close' : 'Add a memory'}
        </button>
      </div>

      {adding && (
        <div className="panel">
          <MemoryForm
            submitLabel="Remember this"
            onSubmit={async (m) => {
              await api.addMemory(m)
              refresh()
            }}
          />
        </div>
      )}

      <h2>About me</h2>
      <ErrorNotice error={about.error} onRetry={about.reload} />
      {about.data && about.data.items.length === 0 && (
        <Empty>Nothing here yet. Add your name, email and anything an agent should always know, with the kind "About me".</Empty>
      )}
      {about.data && about.data.items.length > 0 && (
        <ul className="ruled">
          {about.data.items.map((m) => (
            <li key={m.id}>
              <MemoryRow memory={m} onChanged={refresh} />
            </li>
          ))}
        </ul>
      )}

      <h2>All memories</h2>
      <div className="row" style={{ marginBottom: '1rem' }}>
        <label className="field grow">
          Filter
          <input className="input" value={q} onChange={(e) => { setQ(e.target.value); setOffset(0) }} placeholder="Words in the memory" />
        </label>
        <label className="field">
          Kind
          <select className="input" value={kind} onChange={(e) => { setKind(e.target.value); setOffset(0) }}>
            <option value="">Any</option>
            {KINDS.map((k) => (
              <option key={k} value={k}>
                {KIND_LABEL[k]}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          Project
          <input className="input" value={project} onChange={(e) => { setProject(e.target.value); setOffset(0) }} placeholder="Any" />
        </label>
      </div>
      <ErrorNotice error={list.error} onRetry={list.reload} />
      {list.loading && !list.data && <p className="muted">Loading memories…</p>}
      {list.data && list.data.items.length === 0 && <Empty>No memories match these filters.</Empty>}
      {list.data && list.data.items.length > 0 && (
        <>
          <ul className="ruled" style={{ opacity: list.loading ? 0.6 : 1 }}>
            {list.data.items.map((m) => (
              <li key={m.id}>
                <MemoryRow memory={m} onChanged={refresh} />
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
  )
}
