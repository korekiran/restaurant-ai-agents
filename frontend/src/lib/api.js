// Single place that talks to the backend. The browser never holds a model key:
// every request goes to FastAPI, which owns the credentials.

const BASE = '/api'

async function request(path, options) {
  const response = await fetch(`${BASE}${path}`, options)
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`
    try {
      const body = await response.json()
      detail = body.detail || body.error || detail
    } catch (err) {
      /* response had no JSON body */
    }
    throw new Error(detail)
  }
  return response.json()
}

export const getHealth = () => request('/health')
export const getDashboard = (days = 30) => request(`/dashboard?days=${days}`)
export const getInventory = () => request('/inventory')

export const askAgent = (message, sessionId) =>
  request('/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, session_id: sessionId ?? null })
  })

// ---------------------------------------------------------------- formatting

export const money = (value, compact = false) => {
  if (value === null || value === undefined) return 'n/a'
  const n = Number(value)
  if (compact && Math.abs(n) >= 1000) {
    return `$${(n / 1000).toFixed(n >= 100000 ? 0 : 1)}k`
  }
  return n.toLocaleString('en-US', {
    style: 'currency',
    currency: 'USD',
    maximumFractionDigits: Math.abs(n) >= 1000 ? 0 : 2
  })
}

export const number = (value, digits = 0) => {
  if (value === null || value === undefined) return 'n/a'
  return Number(value).toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits
  })
}

export const percent = (value, digits = 1) =>
  value === null || value === undefined ? 'n/a' : `${Number(value).toFixed(digits)}%`

export const shortDate = (iso) => {
  if (!iso) return ''
  const [, m, d] = iso.split('-')
  return `${m}/${d}`
}

// Formats a cell by column name so tables read correctly without per-table config.
export const formatCell = (column, value) => {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'boolean') return value ? 'Yes' : 'No'
  if (typeof value !== 'number') return String(value)
  if (/cost|value|price|spend|sales|usd/i.test(column)) return money(value)
  if (/pct|percentage|rate/i.test(column)) return percent(value)
  if (/qty|quantity|hours|usage|days|level|point/i.test(column)) return number(value, 2)
  return number(value)
}

export const titleCase = (key) =>
  key
    .replace(/_/g, ' ')
    .replace(/\busd\b/i, 'USD')
    .replace(/\bpct\b/i, '%')
    .replace(/\bqty\b/i, 'quantity')
    .replace(/\buom\b/i, 'unit')
    .replace(/^\w/, (c) => c.toUpperCase())
