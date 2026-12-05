export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

const base = (import.meta.env.VITE_DAR_API_ORIGIN || '').replace(/\/$/, '')
let accessToken: (() => Promise<string | null>) | undefined

/** A mobile host can supply a short-lived Cloudflare Access application token. */
export function configureAccessToken(provider?: () => Promise<string | null>) {
  accessToken = provider
}

async function request(method: string, path: string, body?: unknown, signal?: AbortSignal) {
  const headers = new Headers()
  const token = await accessToken?.()
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const form = body instanceof FormData
  if (body !== undefined && !form) headers.set('Content-Type', 'application/json')
  const response = await fetch(`${base}/api${path}`, {
    method, headers, signal, body: form ? body : JSON.stringify(body),
  })
  if (!response.ok) {
    let message = response.statusText
    try {
      const error = await response.json()
      message = typeof error.detail === 'string' ? error.detail : JSON.stringify(error.detail)
    } catch { /* Use the HTTP error when the proxy returns HTML. */ }
    throw new ApiError(response.status, message || 'Request failed.')
  }
  return response
}

async function json<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await request(method, path, body, signal)
  if (!response.headers.get('Content-Type')?.includes('application/json')) {
    throw new ApiError(401, 'Your session has expired. Sign in to DAR Careers and retry.')
  }
  return response.json() as Promise<T>
}

export const api = {
  get: <T = any>(p: string, signal?: AbortSignal) => json<T>('GET', p, undefined, signal),
  post: <T = any>(p: string, b?: unknown) => json<T>('POST', p, b ?? {}),
  patch: <T = any>(p: string, b: unknown) => json<T>('PATCH', p, b),
  put: <T = any>(p: string, b: unknown) => json<T>('PUT', p, b),
  del: <T = any>(p: string) => json<T>('DELETE', p),
  upload: <T = any>(p: string, f: File) => {
    const fd = new FormData()
    fd.append('file', f)
    return json<T>('POST', p, fd)
  },
  download: async (path: string, fallbackName: string) => {
    const response = await request('GET', path)
    if (response.headers.get('Content-Type')?.includes('text/html')) {
      throw new ApiError(401, 'Your session has expired. Sign in to DAR Careers and retry.')
    }
    const filename = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1] || fallbackName
    const url = URL.createObjectURL(await response.blob())
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.append(link)
    link.click()
    link.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 30_000)
  },
}

export const uid = () => (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`).replace(/-/g, '')

export const money = (n?: number | null, cur = 'GBP') =>
  n == null ? '' : new Intl.NumberFormat('en-GB', { style: 'currency', currency: cur || 'GBP', maximumFractionDigits: 0, notation: n >= 100000 ? 'compact' : 'standard' }).format(n)

export function salaryText(s: any): string | null {
  if (!s) return null
  const c = s.currency || 'GBP'
  if (s.min && s.max && s.min !== s.max) return `${money(s.min, c)} – ${money(s.max, c)}`
  return money(s.max || s.min, c)
}
