import React from 'react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  LabelList,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis
} from 'recharts'
import { INK, SERIES, colorFor } from '../lib/theme.js'
import { money, number, percent, shortDate, titleCase } from '../lib/api.js'

const axisStyle = { fontSize: 12, fill: INK.muted }

function valueFormatter(unit) {
  if (unit === 'USD') return (v) => money(v)
  if (unit === '%') return (v) => percent(v)
  return (v) => number(v, Math.abs(Number(v)) < 10 ? 2 : 0)
}

function tickFormatter(unit) {
  if (unit === 'USD') return (v) => money(v, true)
  if (unit === '%') return (v) => `${Number(v).toFixed(0)}%`
  return (v) => number(v, 0)
}

function ChartTooltip({ active, payload, label, unit, xKey }) {
  if (!active || !payload || !payload.length) return null
  const fmt = valueFormatter(unit)
  const heading = /date/i.test(xKey || '') ? label : label
  return (
    <div className="tooltip">
      <p className="tooltip-head">{heading}</p>
      {payload.map((entry) => (
        <p key={entry.dataKey} className="tooltip-row">
          <span className="swatch" style={{ background: entry.color }} />
          <span className="tooltip-name">{entry.name}</span>
          <span className="tooltip-value">{fmt(entry.value)}</span>
        </p>
      ))}
    </div>
  )
}

/**
 * Renders a chart spec produced by the backend. The data is the query result -
 * nothing is recomputed here.
 */
export default function ChartRenderer({ spec, height = 260, colorByX = false }) {
  if (!spec || !spec.data || spec.data.length === 0) return null
  const { chart_type: type, x_key: xKey, y_keys: yKeys, unit, data } = spec
  const labels = spec.series_labels || {}
  const isDate = /date/i.test(xKey)
  const xTick = isDate ? shortDate : (v) => String(v)
  const showLegend = yKeys.length > 1
  const directLabels = yKeys.length === 1 && data.length <= 12

  const common = (
    <>
      <CartesianGrid stroke={INK.grid} strokeDasharray="0" vertical={false} />
      <XAxis
        dataKey={xKey}
        tickFormatter={xTick}
        tick={axisStyle}
        axisLine={{ stroke: INK.axis }}
        tickLine={false}
        interval="preserveStartEnd"
        minTickGap={24}
      />
      <YAxis
        tick={axisStyle}
        tickFormatter={tickFormatter(unit)}
        axisLine={false}
        tickLine={false}
        width={unit === 'USD' ? 58 : 46}
      />
      <Tooltip
        content={<ChartTooltip unit={unit} xKey={xKey} />}
        cursor={{ stroke: INK.axis, strokeWidth: 1 }}
      />
      {showLegend && (
        <Legend
          verticalAlign="top"
          align="left"
          height={28}
          iconType="plainline"
          wrapperStyle={{ fontSize: 12, color: INK.secondary }}
        />
      )}
    </>
  )

  if (type === 'line' || type === 'area') {
    return (
      <ResponsiveContainer width="100%" height={height}>
        <LineChart data={data} margin={{ top: 8, right: 16, bottom: 4, left: 0 }}>
          {common}
          {yKeys.map((key, i) => (
            <Line
              key={key}
              type="monotone"
              dataKey={key}
              name={labels[key] || titleCase(key)}
              stroke={SERIES[i % SERIES.length]}
              strokeWidth={2}
              dot={false}
              activeDot={{ r: 4, strokeWidth: 2, stroke: '#ffffff' }}
              connectNulls
            />
          ))}
        </LineChart>
      </ResponsiveContainer>
    )
  }

  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart data={data} margin={{ top: 16, right: 16, bottom: 4, left: 0 }}>
        {common}
        {yKeys.map((key, i) => (
          <Bar
            key={key}
            dataKey={key}
            name={labels[key] || titleCase(key)}
            fill={SERIES[i % SERIES.length]}
            radius={[4, 4, 0, 0]}
            maxBarSize={56}
          >
            {colorByX &&
              data.map((row, idx) => (
                <Cell key={idx} fill={colorFor(row[xKey])} />
              ))}
            {directLabels && (
              <LabelList
                dataKey={key}
                position="top"
                formatter={valueFormatter(unit)}
                style={{ fontSize: 11, fill: INK.secondary }}
              />
            )}
          </Bar>
        ))}
      </BarChart>
    </ResponsiveContainer>
  )
}
