export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

export type Section = 'memory' | 'chat' | 'media'

export interface Hit {
  section: Section
  id: string
  chat_id?: string
  title: string
  heading?: string
  snippet: string
  project?: string | null
  date?: string | null
  score: number
  kind?: string
  mime_type?: string
  url?: string
}

export type MemoryKind = 'identity' | 'preference' | 'fact' | 'project' | 'decision'

export interface Memory {
  id: string
  content: string
  kind: MemoryKind
  project: string | null
  pinned: boolean
  source: string
  source_ref: string | null
  created_at: string
  updated_at: string
  archived_at: string | null
}

export type Importance = 'high' | 'medium' | 'low' | 'skip'

export interface ChatSummary {
  id: string
  source: string
  external_id: string | null
  project: string | null
  title: string
  importance: Importance
  date_start: string | null
  date_end: string | null
  tags: string[]
  revision: number
  updated_at: string
}

export interface ChatMedia {
  id: string
  mime_type: string
  filename: string | null
  caption: string | null
  context: string | null
  url?: string
}

export interface Chat extends ChatSummary {
  summary_md: string
  summarizer: string | null
  message_count: number | null
  media: ChatMedia[]
}

export interface VaultItem {
  id: string
  label: string
  category: string
  updated_at: string
}

export interface VaultSecret {
  value: string
  username?: string | null
  url?: string | null
  notes?: string | null
}

export interface VaultReadResult {
  status: 'approved' | 'pending' | 'denied' | 'expired' | 'consumed'
  approval_id?: string
  value?: VaultSecret
}

export interface Client {
  id: string
  name: string
  can_write: boolean
  revoked_at: string | null
  last_used_at: string | null
  created_at: string
  has_token?: boolean
}

export interface ActivityEntry {
  id: number
  client: string | null
  action: string
  detail: Record<string, unknown>
  created_at: string
}

export interface Job {
  id: string
  kind: string
  status: 'queued' | 'running' | 'done' | 'failed'
  payload: Record<string, unknown>
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  updated_at: string
}

export interface Overview {
  counts: { memories: number; chats: number; media: number; vault: number }
  activity: ActivityEntry[]
  jobs: Job[]
  pending_vault_grants?: number
}

export interface Page<T> {
  items: T[]
  total: number
}

let onUnauthorized: (() => void) | null = null
export function setUnauthorizedHandler(fn: () => void) {
  onUnauthorized = fn
}

async function request<T>(path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<T> {
  const headers = new Headers(init.headers)
  if (init.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  let res: Response
  try {
    res = await fetch(path, { ...init, headers, signal, credentials: 'same-origin' })
  } catch (err) {
    if ((err as Error).name === 'AbortError') throw err
    throw new ApiError(0, 'GigaMind is unreachable. Check that the service is running.')
  }
  if (res.status === 401) {
    onUnauthorized?.()
    throw new ApiError(401, 'Your session has ended. Sign in again.')
  }
  const text = await res.text()
  let data: unknown = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = text
    }
  }
  if (!res.ok) {
    const detail =
      data && typeof data === 'object' && 'detail' in data
        ? (data as { detail: unknown }).detail
        : data
    const message = typeof detail === 'string' && detail ? detail : `Request failed (${res.status})`
    throw new ApiError(res.status, message)
  }
  return data as T
}

const json = (body: unknown) => JSON.stringify(body)

function qs(params: Record<string, string | number | boolean | undefined | null>) {
  const out = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== '') out.set(k, String(v))
  }
  const s = out.toString()
  return s ? `?${s}` : ''
}

export const api = {
  session: () => request<{ ok: boolean }>('/api/session'),
  login: (passphrase: string) => request<{ ok: boolean }>('/api/login', { method: 'POST', body: json({ passphrase }) }),
  logout: () => request<{ ok: boolean }>('/api/logout', { method: 'POST' }),

  overview: (signal?: AbortSignal) => request<Overview>('/api/overview', {}, signal),

  search: (q: string, opts: { sections?: string[]; project?: string } = {}, signal?: AbortSignal) =>
    request<{ hits: Hit[] } | Hit[]>(
      `/api/search${qs({ q, sections: opts.sections?.join(','), project: opts.project })}`,
      {},
      signal,
    ).then((r) => (Array.isArray(r) ? r : r.hits)),

  memories: (
    p: { kind?: string; project?: string; q?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ) => request<Page<Memory>>(`/api/memories${qs(p)}`, {}, signal),
  addMemory: (m: { content: string; kind: MemoryKind; project?: string | null; pinned?: boolean }) =>
    request<Memory>('/api/memories', { method: 'POST', body: json(m) }),
  updateMemory: (id: string, patch: Partial<Pick<Memory, 'content' | 'kind' | 'project' | 'pinned'>>) =>
    request<Memory>(`/api/memories/${encodeURIComponent(id)}`, { method: 'PATCH', body: json(patch) }),
  archiveMemory: (id: string) => request<Memory>(`/api/memories/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  chats: (
    p: { project?: string; q?: string; importance?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ) => request<Page<ChatSummary>>(`/api/chats${qs(p)}`, {}, signal),
  chat: (id: string, signal?: AbortSignal) => request<Chat>(`/api/chats/${encodeURIComponent(id)}`, {}, signal),
  archiveChat: (id: string) => request<ChatSummary>(`/api/chats/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  saveThread: (thread_id: string) => request<Job>('/api/save-thread', { method: 'POST', body: json({ thread_id }) }),

  media: (id: string) => request<ChatMedia>(`/api/media/${encodeURIComponent(id)}`),

  vault: (signal?: AbortSignal) =>
    request<VaultItem[] | { items: VaultItem[] }>('/api/vault', {}, signal).then((r) => (Array.isArray(r) ? r : r.items)),
  vaultSet: (item: { label: string; value: string; category: string; username?: string; url?: string; notes?: string }) =>
    request<VaultItem>('/api/vault', { method: 'POST', body: json(item) }),
  vaultDelete: (label: string) => request<{ ok: boolean }>(`/api/vault/${encodeURIComponent(label)}`, { method: 'DELETE' }),
  vaultReveal: (label: string, reason: string) =>
    request<VaultReadResult>(`/api/vault/${encodeURIComponent(label)}/reveal`, { method: 'POST', body: json({ reason }) }),
  vaultClaim: (approvalId: string) => request<VaultReadResult>(`/api/vault/grants/${encodeURIComponent(approvalId)}/claim`, { method: 'POST' }),

  clients: (signal?: AbortSignal) =>
    request<Client[] | { items: Client[] }>('/api/clients', {}, signal).then((r) => (Array.isArray(r) ? r : r.items)),
  createClient: (name: string, can_write: boolean) =>
    request<{ client: Client; token: string }>('/api/clients', { method: 'POST', body: json({ name, can_write }) }),
  revokeClient: (id: string) => request<Client>(`/api/clients/${encodeURIComponent(id)}/revoke`, { method: 'POST' }),
}
