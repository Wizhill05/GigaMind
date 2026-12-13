import { useEffect, useMemo, useRef, useState } from 'react'
import { api, type Chat } from '../api'
import { renderSummary } from '../markdown'
import { ErrorNotice, formatDate, useLoader } from '../ui'

const IMPORTANCE_LABEL: Record<string, string> = {
  high: 'Important',
  medium: 'Useful',
  low: 'Minor',
  skip: 'Not indexed',
}

export function ChatReader({
  chatId,
  focusHeading,
  onClose,
  onArchived,
}: {
  chatId: string
  focusHeading?: string
  onClose: () => void
  onArchived?: () => void
}) {
  const { data: chat, error, loading, reload } = useLoader<Chat>((s) => api.chat(chatId, s), [chatId])
  const bodyRef = useRef<HTMLDivElement>(null)
  const [archiving, setArchiving] = useState(false)
  const [archiveError, setArchiveError] = useState<unknown>(null)
  const [confirmArchive, setConfirmArchive] = useState(false)

  const rendered = useMemo(() => (chat ? renderSummary(chat.summary_md) : null), [chat])

  useEffect(() => {
    setConfirmArchive(false)
    setArchiveError(null)
  }, [chatId])

  // Scroll to and flash the section a search hit landed in.
  useEffect(() => {
    if (!rendered || !bodyRef.current) return
    bodyRef.current.closest('.reader-pane')?.scrollTo({ top: 0 })
    if (!focusHeading) return
    const leaf = focusHeading.split('>').pop()!.trim().toLowerCase()
    const target = Array.from(bodyRef.current.querySelectorAll('h2, h3')).find(
      (h) => h.textContent?.trim().toLowerCase() === leaf,
    )
    if (target) {
      target.scrollIntoView({ block: 'start' })
      target.classList.add('flash')
    }
  }, [rendered, focusHeading])

  const archive = async () => {
    setArchiving(true)
    setArchiveError(null)
    try {
      await api.archiveChat(chatId)
      onArchived?.()
      onClose()
    } catch (e) {
      setArchiveError(e)
    } finally {
      setArchiving(false)
    }
  }

  return (
    <div className="reader">
      <article>
        <div className="row reader-close" style={{ justifyContent: 'space-between' }}>
          <button className="btn quiet" onClick={onClose} style={{ paddingInline: 0 }}>
            Close
          </button>
          {chat && (
            <div className="row" style={{ gap: '0.25rem' }}>
              {confirmArchive ? (
                <>
                  <span className="muted" style={{ fontSize: 'var(--step--1)' }}>
                    Remove this chat from search?
                  </span>
                  <button className="btn quiet danger" onClick={archive} disabled={archiving}>
                    {archiving ? 'Archiving…' : 'Archive'}
                  </button>
                  <button className="btn quiet" onClick={() => setConfirmArchive(false)} disabled={archiving}>
                    Keep
                  </button>
                </>
              ) : (
                <button className="btn quiet" onClick={() => setConfirmArchive(true)}>
                  Archive chat
                </button>
              )}
            </div>
          )}
        </div>
        <ErrorNotice error={archiveError} />
        <ErrorNotice error={error} onRetry={reload} />
        {loading && !chat && <p className="muted">Opening chat…</p>}
        {chat && rendered && (
          <>
            <h1>{chat.title}</h1>
            <div className="meta" style={{ margin: '0.6rem 0 1.5rem' }}>
              {chat.project && <span>{chat.project}</span>}
              <span>{IMPORTANCE_LABEL[chat.importance] ?? chat.importance}</span>
              {chat.date_start && (
                <span>
                  {formatDate(chat.date_start)}
                  {chat.date_end && formatDate(chat.date_end) !== formatDate(chat.date_start)
                    ? ` to ${formatDate(chat.date_end)}`
                    : ''}
                </span>
              )}
              <span>Saved from {chat.source === 't3' ? 'T3 Code' : chat.source}</span>
              {chat.revision > 1 && <span>Revision {chat.revision}</span>}
            </div>
            <div ref={bodyRef} className="prose" dangerouslySetInnerHTML={{ __html: rendered.html }} />
            {chat.media.length > 0 && (
              <section>
                <h2 style={{ marginTop: '2.5rem' }}>Images and files from this chat</h2>
                <div className="figures">
                  {chat.media.map((m) => (
                    <figure key={m.id}>
                      {m.mime_type.startsWith('image/') && m.url ? (
                        <a href={m.url} target="_blank" rel="noreferrer">
                          <img src={m.url} alt={m.caption ?? m.filename ?? 'Image from chat'} loading="lazy" />
                        </a>
                      ) : (
                        <a className="file" href={m.url} target="_blank" rel="noreferrer">
                          {m.filename ?? m.mime_type}
                        </a>
                      )}
                      <figcaption>{m.context || m.caption || m.filename}</figcaption>
                    </figure>
                  ))}
                </div>
              </section>
            )}
          </>
        )}
      </article>
      {rendered && rendered.outline.length > 2 && (
        <nav className="outline" aria-label="Sections in this chat">
          {rendered.outline.map((o) => (
            <a key={o.id} href={`#${o.id}`} className={o.depth === 3 ? 'sub' : undefined} onClick={(e) => {
              e.preventDefault()
              document.getElementById(o.id)?.scrollIntoView({ block: 'start' })
            }}>
              {o.text}
            </a>
          ))}
        </nav>
      )}
    </div>
  )
}
