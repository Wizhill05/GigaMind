import { useCallback, useEffect, useState } from 'react'
import { api, ApiError, setUnauthorizedHandler, type Overview } from './api'
import { Login } from './views/Login'
import { SearchView } from './views/Search'
import { MemoriesView } from './views/Memories'
import { ChatsView } from './views/Chats'
import { VaultView } from './views/Vault'
import { ConnectionsView } from './views/Connections'

type Route =
  | { name: 'search'; chatId?: string; q?: string }
  | { name: 'memories' }
  | { name: 'chats'; chatId?: string }
  | { name: 'vault' }
  | { name: 'connections' }

function parseHash(): Route {
  const raw = window.location.hash.replace(/^#\/?/, '')
  const [path, query = ''] = raw.split('?')
  const parts = path.split('/').filter(Boolean)
  const params = new URLSearchParams(query)
  switch (parts[0]) {
    case 'memories':
      return { name: 'memories' }
    case 'chats':
      return { name: 'chats', chatId: parts[1] ? decodeURIComponent(parts[1]) : undefined }
    case 'vault':
      return { name: 'vault' }
    case 'connections':
      return { name: 'connections' }
    default:
      return { name: 'search', q: params.get('q') ?? undefined, chatId: params.get('chat') ?? undefined }
  }
}

export function navigate(hash: string) {
  if (window.location.hash !== hash) window.location.hash = hash
}

const NAV: { name: Route['name']; label: string; count?: keyof Overview['counts'] }[] = [
  { name: 'search', label: 'Search' },
  { name: 'memories', label: 'Memories', count: 'memories' },
  { name: 'chats', label: 'Saved chats', count: 'chats' },
  { name: 'vault', label: 'Vault', count: 'vault' },
  { name: 'connections', label: 'Connections' },
]

export function App() {
  const [authed, setAuthed] = useState<boolean | null>(null)
  const [route, setRoute] = useState<Route>(parseHash)
  const [overview, setOverview] = useState<Overview | null>(null)

  useEffect(() => {
    setUnauthorizedHandler(() => setAuthed(false))
    api
      .session()
      .then(() => setAuthed(true))
      .catch((e) => setAuthed(e instanceof ApiError && e.status === 401 ? false : true))
  }, [])

  useEffect(() => {
    const onHash = () => setRoute(parseHash())
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])

  const refreshOverview = useCallback(() => {
    api
      .overview()
      .then(setOverview)
      .catch(() => {
        /* the views show their own errors */
      })
  }, [])

  useEffect(() => {
    if (authed) refreshOverview()
  }, [authed, refreshOverview])

  if (authed === null) return null
  if (!authed) return <Login onSignedIn={() => setAuthed(true)} />

  const signOut = async () => {
    try {
      await api.logout()
    } finally {
      setAuthed(false)
    }
  }

  return (
    <div className="shell">
      <aside className="rail">
        <div className="wordmark">
          GigaMind
          <small>Aryan's memory</small>
        </div>
        <nav className="nav" aria-label="Sections">
          {NAV.map((item) => (
            <button
              key={item.name}
              aria-current={route.name === item.name ? 'page' : undefined}
              onClick={() => navigate(`#/${item.name === 'search' ? '' : item.name}`)}
            >
              <span>{item.label}</span>
              {item.count && overview && <span className="count">{overview.counts[item.count]}</span>}
            </button>
          ))}
        </nav>
        <div className="rail-foot">
          {overview?.pending_vault_grants ? (
            <span>
              <span className="pending-dot" aria-hidden />
              {overview.pending_vault_grants} vault {overview.pending_vault_grants === 1 ? 'read' : 'reads'} awaiting approval
            </span>
          ) : null}
          <button className="btn quiet" style={{ alignSelf: 'flex-start', paddingInline: 0 }} onClick={signOut}>
            Sign out
          </button>
        </div>
      </aside>
      <main className="main">
        {route.name === 'search' && <SearchView key={`${route.q ?? ""}|${route.chatId ?? ""}`} initialQuery={route.q} chatId={route.chatId} />}
        {route.name === 'memories' && <MemoriesView onChanged={refreshOverview} />}
        {route.name === 'chats' && <ChatsView chatId={route.chatId} onChanged={refreshOverview} />}
        {route.name === 'vault' && <VaultView onChanged={refreshOverview} />}
        {route.name === 'connections' && <ConnectionsView overview={overview} onChanged={refreshOverview} />}
      </main>
    </div>
  )
}
