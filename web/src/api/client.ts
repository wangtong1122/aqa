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
  let detail: unknown = null
  let message = `请求失败（HTTP ${resp.status}）`
  try {
    const text = await resp.text()
    if (text) {
      try {
        const parsed = JSON.parse(text) as { detail?: unknown; message?: string }
        // FastAPI 的 detail 可能是业务对象或字段校验列表。保留原结构给调用方处理，另提取可直接展示的消息。
        detail = parsed.detail ?? parsed
        if (typeof parsed.detail === 'string') {
          message = parsed.detail
        } else if (parsed.detail && typeof parsed.detail === 'object') {
          const obj = parsed.detail as { message?: string; errors?: string[] }
          if (obj.message) {
            message = obj.message
          } else if (Array.isArray(parsed.detail)) {
            message = parsed.detail
              .map((item: { msg?: string; loc?: string[] }) =>
                item?.loc ? `${item.loc.slice(-1)[0]}: ${item.msg}` : item?.msg || JSON.stringify(item)
              )
              .join('；')
          }
        } else if (parsed.message) {
          message = parsed.message
        }
      } catch {
        message = text.slice(0, 300)
      }
    }
  } catch {
    // 忽略解析异常
  }
  if (resp.status === 401 && unauthorizedHandler) {
    unauthorizedHandler()
  }
  return new ApiError(resp.status, message, detail)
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

  const resp = await fetch(url, {
    method: options.method || 'GET',
    signal: options.signal,
    headers,
    body,
    credentials: 'include',
  })

  if (!resp.ok) {
    throw await parseErrorResponse(resp)
  }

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
  const resp = await fetch(url, {
    method: 'POST',
    headers: buildAuthHeaders(),
    body: formData,
    credentials: 'include',
  })
  if (!resp.ok) {
    throw await parseErrorResponse(resp)
  }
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
  const resp = await fetch(url, {
    method: 'GET',
    headers: buildAuthHeaders(),
    credentials: 'include',
  })
  if (!resp.ok) {
    throw await parseErrorResponse(resp)
  }
  await saveResponseBlob(resp, fallbackFilename)
}

export async function postDownload(path: string, body: unknown, fallbackFilename: string): Promise<void> {
  const url = path.startsWith('/api') ? path : `/api/v1${path}`
  const headers = buildAuthHeaders({ 'Content-Type': 'application/json' })
  const resp = await fetch(url, {
    method: 'POST',
    headers,
    body: JSON.stringify(body ?? {}),
    credentials: 'include',
  })
  if (!resp.ok) {
    throw await parseErrorResponse(resp)
  }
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
      const resp = await fetch(url, {
        method: 'GET',
        // 首次订阅也带上详情快照的游标，服务端只补发快照之后写入的事件。
        headers: buildAuthHeaders({
          Accept: 'text/event-stream',
          ...(callbacks.cursor ? { 'Last-Event-ID': callbacks.cursor } : {}),
        }),
        credentials: 'include',
        signal: controller.signal,
      })
      if (!resp.ok || !resp.body) {
        throw await parseErrorResponse(resp)
      }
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
