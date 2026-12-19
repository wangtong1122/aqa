import type { TaskEventItem } from '@/types/api'

const TOKEN_STORAGE_KEY = 'aqa_access_token'

export function getStoredToken(): string {
  return localStorage.getItem(TOKEN_STORAGE_KEY) || ''
}

export function setStoredToken(token: string): void {
  if (token) {
    localStorage.setItem(TOKEN_STORAGE_KEY, token)
  } else {
    localStorage.removeItem(TOKEN_STORAGE_KEY)
  }
}

export class ApiError extends Error {
  status: number
  detail: unknown
  guardErrors: string[]

  constructor(status: number, message: string, detail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
    if (detail && typeof detail === 'object' && 'errors' in detail && Array.isArray((detail as { errors: unknown }).errors)) {
      this.guardErrors = (detail as { errors: unknown[] }).errors.map(String)
    } else {
      this.guardErrors = []
    }
  }
}

let unauthorizedHandler: (() => void) | null = null

export function registerUnauthorizedHandler(fn: () => void): void {
  unauthorizedHandler = fn
}

function buildAuthHeaders(extra?: Record<string, string>): Record<string, string> {
  const headers: Record<string, string> = { ...(extra || {}) }
  const token = getStoredToken()
  if (token) {
    headers.Authorization = `Bearer ${token}`
  }
  return headers
}

async function parseErrorResponse(resp: Response): Promise<ApiError> {
  const fallback = resp.status >= 500
    ? '服务暂时不可用，请稍后重试。'
    : `请求失败（HTTP ${resp.status}）`
  let parsed: { detail?: unknown; message?: string }
  try {
    parsed = await resp.json()
  } catch {
    // 网关可能返回 HTML 或空响应，不能把原始页面作为提示显示。
    return new ApiError(resp.status, fallback)
  }
  const detail = parsed?.detail ?? parsed
  let message = fallback
  if (typeof detail === 'string' && detail) {
    message = detail
  } else if (Array.isArray(detail)) {
    const fields = detail.map(item => {
      const field = Array.isArray(item?.loc) ? item.loc.at(-1) : null
      if (typeof item?.msg !== 'string') return ''
      return field ? `${field}：${item.msg}` : item.msg
    })
    message = fields.filter(Boolean).join('；') || fallback
  } else if (detail && typeof detail === 'object' && 'message' in detail && typeof detail.message === 'string') {
    message = detail.message || fallback
  }
  return new ApiError(resp.status, message, detail)
}

async function fetchApi(url: string, options: RequestInit): Promise<Response> {
  const token = getStoredToken()
  let response: Response
  try {
    response = await fetch(url, { ...options, credentials: 'include' })
  } catch (err) {
    if (options.signal?.aborted || !(err instanceof TypeError)) throw err
    throw new ApiError(0, '网络连接失败，请检查网络后重试。')
  }
  if (!response.ok) {
    const error = await parseErrorResponse(response)
    // 读取错误正文期间可能已经重新登录，旧请求不应清空新会话。
    if (response.status === 401 && token === getStoredToken() && !options.signal?.aborted) {
      unauthorizedHandler?.()
    }
    throw error
  }
  return response
}

export async function request<T>(
  path: string,
  options: {
    method?: string
    body?: unknown
    query?: Record<string, string | number | boolean | null | undefined>
    headers?: Record<string, string>
    signal?: AbortSignal
  } = {}
): Promise<T> {
  let url = path.startsWith('/api') ? path : `/api/v1${path}`
  if (options.query) {
    const params = new URLSearchParams()
    for (const [k, v] of Object.entries(options.query)) {
      // 只省略未填写的条件。false 和 0 都有明确含义，例如只查非回归用例或只取未读数。
      if (v !== undefined && v !== null && v !== '') {
        params.append(k, String(v))
      }
    }
    const qs = params.toString()
    if (qs) {
      url += (url.includes('?') ? '&' : '?') + qs
    }
  }

  const headers = buildAuthHeaders(options.headers)
  let body: BodyInit | undefined
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify(options.body)
  }

  const resp = await fetchApi(url, {
    method: options.method || 'GET',
    signal: options.signal,
    headers,
    body,
  })


  if (resp.status === 204) {
    return undefined as T
  }
  const ct = resp.headers.get('content-type') || ''
  if (ct.includes('application/json')) {
    return (await resp.json()) as T
  }
  return (await resp.text()) as unknown as T
}

export async function uploadForm<T>(path: string, formData: FormData): Promise<T> {
  const url = path.startsWith('/api') ? path : `/api/v1${path}`
  const resp = await fetchApi(url, {
    method: 'POST',
    headers: buildAuthHeaders(),
    body: formData,
  })
  return (await resp.json()) as T
}

async function saveResponseBlob(resp: Response, fallbackFilename: string): Promise<void> {
  const blob = await resp.blob()
  const disposition = resp.headers.get('content-disposition') || ''
  let filename = fallbackFilename
  const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i)
  const plainMatch = disposition.match(/filename="?([^"]+)"?/i)
  if (utf8Match?.[1]) {
    filename = decodeURIComponent(utf8Match[1])
  } else if (plainMatch?.[1]) {
    filename = plainMatch[1]
  }
  const objUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = objUrl
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  setTimeout(() => URL.revokeObjectURL(objUrl), 2000)
}

export async function downloadFile(path: string, fallbackFilename: string): Promise<void> {
  const url = path.startsWith('/api') ? path : `/api/v1${path}`
  const resp = await fetchApi(url, {
    method: 'GET',
    headers: buildAuthHeaders(),
  })
  await saveResponseBlob(resp, fallbackFilename)
}

export async function postDownload(path: string, body: unknown, fallbackFilename: string): Promise<void> {
  const url = path.startsWith('/api') ? path : `/api/v1${path}`
  const headers = buildAuthHeaders({ 'Content-Type': 'application/json' })
  const resp = await fetchApi(url, {
    method: 'POST',
    headers,
    body: JSON.stringify(body ?? {}),
  })
  await saveResponseBlob(resp, fallbackFilename)
}

/**
 * 基于 fetch 流式读取 SSE（同时携带 Authorization Bearer 与 Cookie），
 * 兼容后端 /api/v1/events/tasks/{task_id} 的 text/event-stream 输出。
 */
export function subscribeTaskStream(
  taskId: string,
  callbacks: {
    cursor?: string
    onEvent: (ev: TaskEventItem) => void
    onDone?: (status?: string) => void
    onError?: (err: Error) => void
  }
): () => void {
  const controller = new AbortController()
  const url = `/api/v1/events/tasks/${encodeURIComponent(taskId)}`

  void (async () => {
    try {
      const resp = await fetchApi(url, {
        method: 'GET',
        // 首次订阅也带上详情快照的游标，服务端只补发快照之后写入的事件。
        headers: buildAuthHeaders({
          Accept: 'text/event-stream',
          ...(callbacks.cursor ? { 'Last-Event-ID': callbacks.cursor } : {}),
        }),
        signal: controller.signal,
      })
      if (!resp.body) throw new Error('任务进度连接中断')
      const reader = resp.body.getReader()
      const decoder = new TextDecoder('utf-8')
      let buffer = ''

      while (!controller.signal.aborted) {
        const { done, value } = await reader.read()
        // 只有收到业务事件 done 才算正常结束。传输层提前关闭时交由工作台查询任务状态。
        if (done) throw new Error('任务进度连接中断')
        // 服务端使用 CRLF，代理也可能转成 LF。保留末尾不完整的事件，等待下一段。
        buffer += decoder.decode(value, { stream: true })
        const chunks = buffer.split(/\r?\n\r?\n/)
        buffer = chunks.pop() || ''
        for (const chunk of chunks) {
          if (controller.signal.aborted) return
          const payload = chunk.split(/\r?\n/)
            .filter(line => line.startsWith('data:'))
            .map(line => line.slice(5).trimStart())
            .join('\n')
          if (!payload) continue
          const ev = JSON.parse(payload) as TaskEventItem
          if (ev.type === 'done') {
            callbacks.onDone?.(ev.status)
            return
          }
          callbacks.onEvent(ev)
        }
      }
    } catch (err) {
      // 主动切换任务会中止旧请求，此时不能再次触发旧任务的轮询。
      if (!controller.signal.aborted) callbacks.onError?.(err instanceof Error ? err : new Error(String(err)))
    } finally {
      controller.abort()
    }
  })()

  return () => {
    controller.abort()
  }
}
