import React, { useEffect, useState } from 'react'
import ChatPanel from './components/ChatPanel.jsx'
import Dashboard from './components/Dashboard.jsx'
import InventoryPanel from './components/InventoryPanel.jsx'
import { getHealth, getInventory } from './lib/api.js'

const TABS = [
  { id: 'dashboard', label: 'Dashboard' },
  { id: 'chat', label: 'AI assistant' },
  { id: 'inventory', label: 'Inventory' }
]

export default function App() {
  const [tab, setTab] = useState('dashboard')
  const [health, setHealth] = useState(null)
  const [inventory, setInventory] = useState(null)
  const [inventoryError, setInventoryError] = useState(null)

  const loadInventory = () =>
    getInventory().then(setInventory).catch(setInventoryError)

  useEffect(() => {
    getHealth().then(setHealth).catch(() => setHealth(null))
    loadInventory()
  }, [])

  const llmMode = health?.app?.llm_mode
  const dbMissing = health && health.status !== 'ok'

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="mark">UH</span>
          <div>
            <strong>Restaurant AI Agents</strong>
            <span className="muted small">Two-agent AI platform · demo</span>
          </div>
        </div>

        <nav className="tabs">
          {TABS.map((t) => (
            <button
              key={t.id}
              className={tab === t.id ? 'active' : ''}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>

        <div className="status">
          {health && (
            <>
              <span
                className={`chip ${llmMode === 'live' ? 'chip-live' : 'chip-demo'}`}
                title={
                  llmMode === 'live'
                    ? `Narration by ${health.app.llm_model}. Numbers always come from SQL.`
                    : 'No model credentials configured. Answers use the deterministic narrator; numbers are identical either way.'
                }
              >
                {llmMode === 'live' ? `LLM: ${health.app.llm_model}` : 'Deterministic demo mode'}
              </span>
              <span className="chip chip-quiet">
                data through {health.latest_business_date || '—'}
              </span>
            </>
          )}
        </div>
      </header>

      {dbMissing && (
        <div className="banner banner-critical topbanner">
          Warehouse not found. Run <code>python backend/load_data.py</code> then{' '}
          <code>python backend/seed_data.py</code>, and reload.
        </div>
      )}

      <main>
        {tab === 'dashboard' && (
          <Dashboard inventorySummary={inventory?.summary} />
        )}
        {tab === 'chat' && <ChatPanel />}
        {tab === 'inventory' && (
          <InventoryPanel
            data={inventory}
            error={inventoryError}
            onRetry={() => {
              setInventoryError(null)
              loadInventory()
            }}
          />
        )}
      </main>

      <footer className="footer">
        <span>
          Demonstration data. Sales, labour, reservations and guest survey come from
          the loaded CSV extracts; inventory is simulated. Fictional locations — not
          real operational records.
        </span>
        <span className="muted">
          Personal portfolio project · FastAPI · LangGraph · SQLite · React
        </span>
      </footer>
    </div>
  )
}
