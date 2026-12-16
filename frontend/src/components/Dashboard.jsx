import React, { useEffect, useState } from 'react'
import ChartRenderer from './ChartRenderer.jsx'
import { Banner, Card, DataTable, ErrorState, KpiCard, Loading } from './common.jsx'
import { getDashboard, money, number, percent } from '../lib/api.js'
import { seedColors } from '../lib/theme.js'

const RANGES = [
  { days: 7, label: '7 days' },
  { days: 30, label: '30 days' },
  { days: 56, label: 'All 56 days' }
]

export default function Dashboard({ inventorySummary }) {
  const [days, setDays] = useState(30)
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [loading, setLoading] = useState(true)

  const load = (range) => {
    setLoading(true)
    getDashboard(range)
      .then((payload) => {
        seedColors(payload.restaurants.map((r) => r.restaurant_name))
        setData(payload)
        setError(null)
      })
      .catch(setError)
      .finally(() => setLoading(false))
  }

  useEffect(() => {
    load(days)
  }, [days])

  if (error) return <ErrorState error={error} onRetry={() => load(days)} />
  if (loading && !data) return <Loading label="Loading dashboard…" />
  if (!data) return null

  const k = data.kpis
  const defs = data.metric_definitions || {}
  const gaps = data.labor_coverage_gaps || []

  const revenueChart = {
    chart_type: 'line',
    x_key: 'business_date',
    y_keys: ['net_sales', 'labor_cost'],
    unit: 'USD',
    series_labels: { net_sales: 'Net sales', labor_cost: 'Labor cost' },
    data: data.revenue_trend
  }

  const restaurantChart = {
    chart_type: 'bar',
    x_key: 'restaurant_name',
    y_keys: ['net_sales'],
    unit: 'USD',
    series_labels: { net_sales: 'Net sales' },
    data: data.restaurants
  }

  const daypartChart = {
    chart_type: 'bar',
    x_key: 'daypart',
    y_keys: ['net_sales'],
    unit: 'USD',
    series_labels: { net_sales: 'Net sales' },
    data: data.dayparts
  }

  return (
    <div className="stack">
      <div className="toolbar">
        <div>
          <h1>Portfolio overview</h1>
          <p className="muted small">
            {data.period.label} · {data.period.start} to {data.period.end} · POS feed
            loaded through {data.freshness?.sales_through}
          </p>
        </div>
        <div className="segmented" role="group" aria-label="Date range">
          {RANGES.map((r) => (
            <button
              key={r.days}
              className={r.days === days ? 'active' : ''}
              onClick={() => setDays(r.days)}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>

      {gaps.length > 0 && (
        <Banner tone="warning">
          <strong>Incomplete labour feed.</strong> No labour record for{' '}
          {gaps.map((g) => `${g.restaurant_name} on ${g.business_date}`).join(', ')}.
          Those days are excluded from both sides of the labour percentage, so it
          is computed on matched days only.
        </Banner>
      )}

      <div className="kpi-grid">
        <KpiCard
          label="Net sales"
          value={money(k.net_sales)}
          hint={`${number(k.checks)} checks · ${number(k.covers)} covers`}
          definition={defs.net_sales?.definition}
        />
        <KpiCard
          label="Average check"
          value={money(k.average_check)}
          hint={`${money(k.net_sales / k.covers)} per cover`}
          definition={defs.average_check?.definition}
        />
        <KpiCard
          label="Labor cost"
          value={money(k.labor_cost)}
          hint={`${number(k.labor_hours, 0)} hours`}
          definition={defs.labor_cost?.definition}
        />
        <KpiCard
          label="Labor percentage"
          value={percent(k.labor_pct)}
          hint="of net sales on matched days"
          tone={k.labor_pct > 32 ? 'warning' : 'good'}
          definition={defs.labor_pct?.definition}
        />
        <KpiCard
          label="RevPASH"
          value={money(k.revpash)}
          hint="per available seat hour"
          definition={defs.revpash?.definition}
        />
        <KpiCard
          label="Guest score"
          value={k.guest_score ? `${k.guest_score} / 5` : '—'}
          hint="response-weighted average"
          tone={k.guest_score >= 4.5 ? 'good' : 'neutral'}
          definition={defs.guest_score?.definition}
        />
        <KpiCard
          label="No-show rate"
          value={percent(k.no_show_rate)}
          hint={`${number(k.booked_covers)} covers booked`}
          tone={k.no_show_rate > 8 ? 'warning' : 'good'}
          definition={defs.no_show_rate?.definition}
        />
        <KpiCard
          label="Inventory alerts"
          value={
            inventorySummary ? number(inventorySummary.items_below_reorder) : '—'
          }
          hint="below reorder point (simulated)"
          tone={
            inventorySummary && inventorySummary.items_below_reorder > 0
              ? 'warning'
              : 'good'
          }
        />
      </div>

      <Card
        title="Revenue and labour trend"
        subtitle="Net sales and labour cost per business day, from the POS and labour extracts"
      >
        <ChartRenderer spec={revenueChart} height={280} />
      </Card>

      <div className="grid-2">
        <Card title="Net sales by restaurant" subtitle={data.period.label}>
          <ChartRenderer spec={restaurantChart} height={240} colorByX />
        </Card>
        <Card
          title="Net sales by daypart"
          subtitle="The POS extract reports lunch and dinner"
        >
          <ChartRenderer spec={daypartChart} height={240} />
        </Card>
      </div>

      <Card
        title="Restaurant performance"
        subtitle="The same certified metrics the Business Analytics agent uses"
      >
        <DataTable
          columns={[
            'restaurant_name',
            'net_sales',
            'checks',
            'covers',
            'average_check',
            'labor_cost',
            'labor_pct',
            'revpash',
            'guest_score'
          ]}
          rows={data.restaurants}
        />
      </Card>

      <Banner>
        {data.data_banner} Sales, labour, reservations and guest survey figures come
        from the loaded CSV extracts; the inventory domain is simulated. Definitions
        are in the metric dictionary and appear on hover.
      </Banner>
    </div>
  )
}
