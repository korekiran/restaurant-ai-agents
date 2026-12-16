import React from 'react'
import { formatCell, titleCase } from '../lib/api.js'

export function Card({ title, subtitle, action, children, className = '' }) {
  return (
    <section className={`card ${className}`}>
      {(title || action) && (
        <header className="card-head">
          <div>
            {title && <h2>{title}</h2>}
            {subtitle && <p className="muted small">{subtitle}</p>}
          </div>
          {action}
        </header>
      )}
      {children}
    </section>
  )
}

export function KpiCard({ label, value, hint, tone = 'neutral', definition }) {
  return (
    <div className={`kpi kpi-${tone}`} title={definition || ''}>
      <span className="kpi-label">{label}</span>
      <strong className="kpi-value">{value}</strong>
      {hint && <span className="kpi-hint">{hint}</span>}
    </div>
  )
}

export function DataTable({ columns, rows, maxRows = 50, caption }) {
  if (!rows || rows.length === 0) {
    return <p className="muted small">No rows.</p>
  }
  const cols = columns && columns.length ? columns : Object.keys(rows[0])
  return (
    <div className="table-wrap">
      {caption && <p className="muted small table-caption">{caption}</p>}
      <table>
        <thead>
          <tr>
            {cols.map((c) => (
              <th key={c} className={typeof rows[0][c] === 'number' ? 'num' : ''}>
                {titleCase(c)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.slice(0, maxRows).map((row, i) => (
            <tr key={i}>
              {cols.map((c) => (
                <td key={c} className={typeof row[c] === 'number' ? 'num' : ''}>
                  {formatCell(c, row[c])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {rows.length > maxRows && (
        <p className="muted small">Showing {maxRows} of {rows.length} rows.</p>
      )}
    </div>
  )
}

export function Banner({ children, tone = 'info' }) {
  return <div className={`banner banner-${tone}`}>{children}</div>
}

export function Loading({ label = 'Loading…' }) {
  return <div className="loading">{label}</div>
}

export function ErrorState({ error, onRetry }) {
  return (
    <div className="banner banner-critical">
      <strong>Could not load data.</strong> {String(error)}
      {onRetry && (
        <button className="link-button" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  )
}
