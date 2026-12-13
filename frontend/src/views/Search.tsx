import { useEffect, useRef, useState } from 'react'
import { api, type Hit } from '../api'
import { plainSnippet } from '../markdown'
import { navigate } from '../App'
import { Empty, ErrorNotice, formatDate, Highlight, KIND_LABEL, useDebounced } from '../ui'
import { ChatReader } from './ChatReader'

const SECTIONS = [
  { key: 'memories', label: 'Memories' },
  { key: 'chats', label: 'Chats' },
  { key: 'media', label: 'Images and files' },
] as const

type SectionKey = (typeof SECTIONS)[number]['key']

function hitLabel(hit: Hit) {
  if (hit.section === 'memory') return KIND_LABEL[hit.kind ?? ''] ?? 'Memory'
  if (hit.section === 'chat') return 'Chat'
  return hit.mime_type?.startsWith('image/') ? 'Image' : 'File'
}

export function SearchView({ initialQuery, chatId }: { initialQuery?: string; chatId?: string }) {
  const [query, setQuery] = useState(initialQuery ?? '')
  const [sections, setSections] = useState<SectionKey[]>(['memories', 'chats', 'media'])
  const [hits, setHits] = useState<Hit[] | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [loading, setLoading] = useState(false)
  const [focus, setFocus] = useState<{ chatId: string; heading?: string } | null>(chatId ? { chatId } : null)
  const [attempt, setAttempt] = useState(0)
  const debounced = useDebounced(query.trim(), 300)
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!debounced) {
      setHits(null)
      setError(null)
      return
    }
    const ctrl = new AbortController()
    setLoading(true)
    setError(null)
    api
      .search(debounced, { sections }, ctrl.signal)
      .then((h) => !ctrl.signal.aborted && setHits(h))
      .catch((e) => !ctrl.signal.aborted && setError(e))
      .finally(() => !ctrl.signal.aborted && setLoading(false))
    return () => ctrl.abort()
  }, [debounced, sections, attempt])

  // Keep the query in the URL so a search can be shared or revisited.
  useEffect(() => {
    const params = new URLSearchParams()
    if (debounced) params.set('q', debounced)
    if (focus) params.set('chat', focus.chatId)
    const next = `#/${params.toString() ? `?${params}` : ''}`
    if (window.location.hash !== next) window.history.replaceState(null, '', next)
  }, [debounced, focus])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === '/' && document.activeElement?.tagName !== 'INPUT' && document.activeElement?.tagName !== 'TEXTAREA') {
        e.preventDefault()
        inputRef.current?.focus()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const toggle = (key: SectionKey) =>
    setSections((s) => (s.includes(key) ? (s.length > 1 ? s.filter((k) => k !== key) : s) : [...s, key]))

  const open = (hit: Hit) => {
    if (hit.section === 'chat') setFocus({ chatId: hit.chat_id ?? hit.id, heading: hit.heading })
    else if (hit.section === 'memory') navigate(`#/memories`)
    else if (hit.url) window.open(hit.url, '_blank', 'noopener')
  }

  return (
    <div className={`split ${focus ? 'has-reader' : ''}`} style={focus ? undefined : { display: 'block' }}>
      <div className={focus ? 'list-pane' : 'page'}>
        <div className="page-head">
          <div>
            <h1>Search your memory</h1>
            <p className="lede">Everything your agents can find: memories, saved chats, and the images and files from them.</p>
          </div>
        </div>
        <div className="searchbar">
          <label htmlFor="q" className="visually-hidden">
            Search
          </label>
          <input
            id="q"
            ref={inputRef}
            type="search"
            placeholder="What did I decide about…"
            autoFocus
            autoComplete="off"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
        <div className="chips" role="group" aria-label="Search in">
          {SECTIONS.map((s) => (
            <button key={s.key} className="chip" aria-pressed={sections.includes(s.key)} onClick={() => toggle(s.key)}>
              {s.label}
            </button>
          ))}
        </div>

        <div aria-live="polite" style={{ marginTop: '1.25rem' }}>
          <ErrorNotice error={error} onRetry={() => setAttempt((a) => a + 1)} />
          {loading && !hits && <p className="muted">Searching…</p>}
          {!debounced && (
            <Empty>
              Ask the way you'd ask an agent: a project name, an error message, a decision, a person. Press / to jump here
              from anywhere.
            </Empty>
          )}
          {debounced && hits && hits.length === 0 && !loading && (
            <Empty>Nothing matches "{debounced}". Try fewer words, or a project or file name.</Empty>
          )}
          {hits && hits.length > 0 && (
            <ul className="ruled" style={{ opacity: loading ? 0.6 : 1 }}>
              {hits.map((hit) => {
                const current = focus && hit.section === 'chat' && (hit.chat_id ?? hit.id) === focus.chatId
                return (
                  <li key={`${hit.section}:${hit.id}`}>
                    <button className="hit" onClick={() => open(hit)} aria-current={current ? 'true' : undefined}>
                      <span className="hit-kind">{hitLabel(hit)}</span>
                      <span>
                        {hit.section === 'media' && hit.url && hit.mime_type?.startsWith('image/') && (
                          <img className="thumb" src={hit.url} alt="" loading="lazy" style={{ float: 'right', marginLeft: '1rem' }} />
                        )}
                        {hit.section !== 'memory' && (
                          <span className="hit-title">
                            <Highlight text={hit.title} query={debounced} />
                          </span>
                        )}
                        <p className="hit-snippet">
                          <Highlight text={plainSnippet(hit.snippet)} query={debounced} />
                        </p>
                        <span className="meta">
                          {hit.project && <span>{hit.project}</span>}
                          {hit.heading && <span>{hit.heading}</span>}
                          {hit.date && <span>{formatDate(hit.date)}</span>}
                        </span>
                      </span>
                    </button>
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      </div>
      {focus && (
        <div className="reader-pane">
          <ChatReader chatId={focus.chatId} focusHeading={focus.heading} onClose={() => setFocus(null)} />
        </div>
      )}
    </div>
  )
}
