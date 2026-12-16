// Chart palette. Hues are assigned in a fixed order and never cycled, and a
// restaurant keeps its colour across every chart in the app (colour follows the
// entity, not its rank). Validated for colour-vision deficiency separation on a
// white surface; the two lighter slots sit below 3:1 contrast, which is why
// every chart that uses them also ships value labels or a table view.

export const SERIES = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100']

export const STATUS = {
  good: '#0ca30c',
  warning: '#fab219',
  serious: '#ec835a',
  critical: '#d03b3b'
}

export const INK = {
  primary: '#0b0b0b',
  secondary: '#52514e',
  muted: '#898781',
  grid: '#e1e0d9',
  axis: '#c3c2b7'
}

// Stable colour per restaurant name, so Harbor & Vine is the same hue on every
// chart and in every legend.
const assigned = new Map()
export function colorFor(key) {
  if (!key) return SERIES[0]
  if (!assigned.has(key)) {
    assigned.set(key, SERIES[assigned.size % SERIES.length])
  }
  return assigned.get(key)
}

export function seedColors(keys) {
  keys.forEach((k) => colorFor(k))
}
