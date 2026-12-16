import { lazy, Suspense, useEffect, useState } from 'react'
import { getOverview, setReportScope, clearReportScope } from '../api'
import DashboardFilters from '../components/DashboardFilters'
import { stickyFilterCard } from '../components/KoneUI'
import PriorityPage        from './PriorityPage'
import AnalyticsPage       from './AnalyticsPage'
import BandwidthPage       from './BandwidthPage'
import InsightsPage        from './InsightsPage'
import UtilityRatePage     from './UtilityRatePage'
import DashboardExtrasPage from './DashboardExtrasPage'
import GrowthForecastPage  from './GrowthForecastPage'
import Service2Page        from './Service2Page'
import SlaPage             from './SlaPage'
// The 3D board carries three.js with it — the heaviest thing in the bundle by
// some way — so it loads when its pill is clicked rather than with the page.
const ThreeDDashboardPage = lazy(() => import('./ThreeDDashboardPage'))

const REPORTS = [
  { id: 'priority',    label: 'Priority Tracker', icon: <FlagIcon /> },
  { id: 'analytics',   label: 'Analytics',        icon: <ChartIcon /> },
  { id: 'bandwidth',   label: 'Bandwidth',        icon: <BoltIcon /> },
  { id: 'insights',    label: 'Insights',         icon: <SparklesIcon /> },
  { id: 'utility-rate',label: 'Utility Rate',     icon: <GaugeIcon /> },
  { id: 'extras',      label: 'Dashboard Extras', icon: <GridIcon /> },
  { id: 'growth',      label: 'Growth & Capacity', icon: <TrendIcon /> },
  { id: 'service2',    label: 'Service 2',         icon: <JourneyIcon /> },
  { id: 'sla',         label: 'SLA & Time',        icon: <ClockIcon /> },
  { id: 'three-d',     label: '3D Board',          icon: <CubeIcon /> },
]

const INIT_FILTERS = { assigned_to: '', team: '', area: '', sub_category: '' }

export default function ExperimentalReportsPage({ sessionId, onSessionExpired, onBack, initialReport }) {
  const [active, setActive] = useState(initialReport ?? 'priority')

  // One bar for the whole section. Every report below reads the same period
  // and the same dimensions, because a page where some columns answer for the
  // selection and others for everything is not a report, it is a trap.
  const [filters, setFilters] = useState(INIT_FILTERS)
  const [range, setRange] = useState({ from: '', to: '' })
  const [overview, setOverview] = useState(null)

  useEffect(() => {
    if (!sessionId) return
    getOverview(sessionId).then(setOverview).catch(() => {})
  }, [sessionId])

  // Set during render, not in an effect. React runs a child's effects before
  // its parent's, so a scope set in an effect here was always one beat behind:
  // the reports below had already fired their requests with the previous
  // filters, and only the few that take the scope as a prop showed the new
  // ones. Assigning it here is idempotent and happens before any child mounts.
  setReportScope({ ...filters, date_from: range.from, date_to: range.to })

  // Cleared on the way out, so the scope belongs to this section and leaves
  // with it rather than following the reader back to the Dashboard.
  useEffect(() => clearReportScope, [])

  const onFilter = (key, value) => {
    if (key === '__reset__') { setFilters(INIT_FILTERS); return }
    setFilters(f => ({ ...f, [key]: value }))
  }

  // The reports fetch on mount, so a filter change has to remount them.
  const scopeKey = JSON.stringify([filters, range])

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>

      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
        <div>
          <button
            onClick={onBack}
            style={{
              display: 'flex', alignItems: 'center', gap: 6, background: 'none', border: 'none',
              color: '#1450f5', fontSize: 13, fontWeight: 600, cursor: 'pointer', padding: 0,
              fontFamily: 'Inter, sans-serif', marginBottom: 6,
            }}
          >
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
              <line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>
            </svg>
            Back to Dashboard
          </button>
          <h2 style={{ fontSize: 20, fontWeight: 800, color: '#141414', margin: 0, letterSpacing: '-0.02em' }}>Experimental Reports</h2>
          <p style={{ fontSize: 12, color: '#6e6e6e', margin: '4px 0 0' }}>
            Legacy and in-progress views, still fed by the same connected sheet.
          </p>
        </div>
      </div>

      {/* One filter bar, governing every report below it */}
      <div style={stickyFilterCard}>
        <DashboardFilters overview={overview} filters={filters} range={range}
                          onFilter={onFilter} onRange={setRange} />
      </div>

      {/* Report pills */}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, background: '#fff', border: '1px solid #e8e2d6', borderRadius: 12, padding: 8 }}>
        {REPORTS.map(r => {
          const isActive = active === r.id
          return (
            <button
              key={r.id}
              onClick={() => setActive(r.id)}
              style={{
                display: 'flex', alignItems: 'center', gap: 6,
                padding: '7px 14px', fontSize: 13, fontWeight: isActive ? 700 : 500,
                border: 'none', borderRadius: 8, cursor: 'pointer',
                background: isActive ? '#1450f5' : 'transparent',
                color: isActive ? '#fff' : '#6e6e6e',
                fontFamily: 'Inter, sans-serif', transition: 'all 0.15s',
              }}
            >
              <span style={{ opacity: isActive ? 1 : 0.7 }}>{r.icon}</span>
              {r.label}
            </button>
          )
        })}
      </div>

      <div>
        {active === 'priority'     && <PriorityPage key={scopeKey}        sessionId={sessionId} onSessionExpired={onSessionExpired} />}
        {active === 'analytics'    && <AnalyticsPage key={scopeKey}        scope={{ filters, range }} sessionId={sessionId} onSessionExpired={onSessionExpired} />}
        {active === 'bandwidth'    && <BandwidthPage key={scopeKey}        sessionId={sessionId} onSessionExpired={onSessionExpired} />}
        {active === 'insights'     && <InsightsPage key={scopeKey}         sessionId={sessionId} onSessionExpired={onSessionExpired} />}
        {active === 'utility-rate' && <UtilityRatePage key={scopeKey}      sessionId={sessionId} onSessionExpired={onSessionExpired} />}
        {active === 'extras'       && <DashboardExtrasPage key={scopeKey}  scope={{ filters, range }} sessionId={sessionId} onSessionExpired={onSessionExpired} />}
        {active === 'growth'       && <GrowthForecastPage key={scopeKey}   sessionId={sessionId} onSessionExpired={onSessionExpired} />}
        {active === 'service2'     && <Service2Page key={scopeKey} />}
        {active === 'sla'          && <SlaPage key={scopeKey} />}
        {active === 'three-d'      && (
          <Suspense fallback={
            <div style={{ background: '#fff', border: '1px solid #e8e2d6', borderRadius: 12,
                          minHeight: 420, display: 'flex', alignItems: 'center',
                          justifyContent: 'center', color: '#6e6e6e', fontSize: 13 }}>
              Loading the 3D board…
            </div>
          }>
            <ThreeDDashboardPage key={scopeKey} sessionId={sessionId} onSessionExpired={onSessionExpired} />
          </Suspense>
        )}
      </div>

    </div>
  )
}

function FlagIcon() {
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"/><line x1="4" y1="22" x2="4" y2="15"/></svg>
}
function ChartIcon() {
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/><line x1="2" y1="20" x2="22" y2="20"/></svg>
}
function BoltIcon() {
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
}
function SparklesIcon() {
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 3L13.5 8.5L19 10L13.5 11.5L12 17L10.5 11.5L5 10L10.5 8.5Z"/><path d="M19 3L19.75 5.25L22 6L19.75 6.75L19 9L18.25 6.75L16 6L18.25 5.25Z"/><path d="M5 17L5.5 18.5L7 19L5.5 19.5L5 21L4.5 19.5L3 19L4.5 18.5Z"/></svg>
}
function GaugeIcon() {
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 22C6.477 22 2 17.523 2 12S6.477 2 12 2s10 4.477 10 10"/><path d="M12 16V12"/><path d="M8 12H4"/><path d="M16 12h-1"/><circle cx="12" cy="12" r="1" fill="currentColor"/></svg>
}
function JourneyIcon() {
  // Three rising steps — the plan-to-delivery progression that tab is about.
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
      <path d="M4 19V13" /><path d="M10 19V9" /><path d="M16 19V5" /><path d="M22 19H2" />
    </svg>
  )
}

function ClockIcon() {
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
}

function CubeIcon() {
  // A box seen in perspective — the one report drawn in three dimensions.
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
         strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z" />
      <polyline points="3.27 6.96 12 12.01 20.73 6.96" />
      <line x1="12" y1="22.08" x2="12" y2="12" />
    </svg>
  )
}

function TrendIcon() {
  // A line stepping up and to the right — the one report about next year.
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
         strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="23 6 13.5 15.5 8.5 10.5 1 18" />
      <polyline points="17 6 23 6 23 12" />
    </svg>
  )
}

function GridIcon() {
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>
}
