import React from 'react'
import ChartRenderer from './ChartRenderer.jsx'
import { Banner, Card, DataTable, ErrorState, KpiCard, Loading } from './common.jsx'
import { money, number, percent } from '../lib/api.js'

export default function InventoryPanel({ data, error, onRetry }) {
  if (error) return <ErrorState error={error} onRetry={onRetry} />
  if (!data) return <Loading label="Loading inventory…" />

  const s = data.summary

  const usageChart = {
    chart_type: 'line',
    x_key: 'business_date',
    y_keys: ['value_usd'],
    unit: 'USD',
    series_labels: { value_usd: 'Cost of product used' },
    data: data.usage_trend
  }

  const wasteChart = {
    chart_type: 'bar',
    x_key: 'ingredient_name',
    y_keys: ['waste_value'],
    unit: 'USD',
    series_labels: { waste_value: 'Waste value' },
    data: (data.waste_by_ingredient || []).slice(0, 8)
  }

  const supplierChart = {
    chart_type: 'bar',
    x_key: 'supplier_name',
    y_keys: ['on_time_pct'],
    unit: '%',
    series_labels: { on_time_pct: 'On-time delivery' },
    data: data.supplier_performance || []
  }

  return (
    <div className="stack">
      <div className="toolbar">
        <div>
          <h1>Inventory intelligence</h1>
          <p className="muted small">
            Stock position as of {data.as_of} · consumption and waste over the last
            14 days
          </p>
          <p className="muted small">
            <strong>Simulated domain.</strong> The provided extracts contain no
            inventory feed, so stock, suppliers and purchase orders are generated —
            with depletion driven by the real daily covers in the POS extract.
          </p>
        </div>
      </div>

      <div className="kpi-grid">
        <KpiCard
          label="Inventory value"
          value={money(s.inventory_value)}
          hint="on hand, at unit cost"
        />
        <KpiCard
          label="Below reorder point"
          value={number(s.items_below_reorder)}
          hint="item / restaurant combinations"
          tone={s.items_below_reorder > 0 ? 'warning' : 'good'}
        />
        <KpiCard
          label="Reorder proposals"
          value={number(s.reorder_proposals)}
          hint={`${money(s.proposed_spend)} estimated`}
        />
        <KpiCard
          label="Waste (14 days)"
          value={money(s.waste_value_14d)}
          hint={`${percent(s.waste_pct_14d)} of product used`}
          tone={s.waste_pct_14d > 3 ? 'warning' : 'good'}
        />
      </div>

      <Card
        title="Reorder recommendations"
        subtitle="Reorder point = average daily usage × supplier lead time + safety stock. Order quantity is rounded up to the supplier's pack size."
      >
        <Banner tone="warning">
          Proposals for human review. {data.notice}
        </Banner>
        <DataTable
          columns={[
            'restaurant_name',
            'ingredient_name',
            'available_qty',
            'on_order_qty',
            'avg_daily_usage',
            'reorder_point',
            'recommended_qty',
            'pack_description',
            'supplier_name',
            'lead_time_days',
            'estimated_cost'
          ]}
          rows={data.reorder_proposals}
          maxRows={15}
        />
      </Card>

      <Card
        title="Low stock and stockout risk"
        subtitle="Days of cover is a projection from recent usage, not a measured value"
      >
        <DataTable
          columns={[
            'restaurant_name',
            'ingredient_name',
            'available_qty',
            'stock_uom',
            'reorder_point',
            'avg_daily_usage',
            'days_of_cover',
            'expected_stockout_date',
            'supplier_name'
          ]}
          rows={data.low_stock}
          maxRows={15}
        />
      </Card>

      <div className="grid-2">
        <Card title="Product used per day" subtitle="Cost of ingredients depleted">
          <ChartRenderer spec={usageChart} height={240} />
        </Card>
        <Card title="Waste by ingredient" subtitle="Last 14 days, top contributors">
          <ChartRenderer spec={wasteChart} height={240} />
        </Card>
      </div>

      <div className="grid-2">
        <Card
          title="Supplier delivery performance"
          subtitle="Measured from the purchase order ledger"
        >
          <ChartRenderer spec={supplierChart} height={240} />
        </Card>
        <Card title="Inventory value by restaurant">
          <DataTable
            columns={['restaurant_name', 'item_count', 'stock_value', 'on_order_value']}
            rows={data.value_by_restaurant}
          />
        </Card>
      </div>

      <Card title="Highest consumption" subtitle="Last 14 days by cost of product used">
        <DataTable
          columns={['ingredient_name', 'quantity', 'stock_uom', 'value_usd']}
          rows={data.top_consumption}
          maxRows={10}
        />
      </Card>

      <Banner>{data.data_banner}</Banner>
    </div>
  )
}
