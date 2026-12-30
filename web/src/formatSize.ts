export function fmtSize(n: unknown): string {
  const v = Number(n || 0)
  if (!Number.isFinite(v) || v <= 0) return ''
  if (v < 1024) return Math.round(v) + ' B'
  const units = ['KB', 'MB', 'GB']
  let value = v / 1024
  let unit = 0
  while (unit < units.length - 1) {
    const decimals = unit === units.length - 1 ? 2 : 1
    const text = value.toFixed(decimals).replace(/\.?0+$/, '')
    if (Number(text) < 1024) return text + ' ' + units[unit]
    value /= 1024
    unit++
  }
  return value.toFixed(2).replace(/\.?0+$/, '') + ' ' + units[unit]
}
