import { useEffect, useState, useCallback, useRef } from 'react'
import {
  getOverview, getHubHealth,
  getByArea, getByAssignee,
  getStackedByTeam, getStackedByCreator,
  getMonthlyStacked, getInflowOutflow,
} from '../api'
import HubHealthBar     from '../components/HubHealthBar'
import DashboardFilters from '../components/DashboardFilters'
import { PeriodPickerButton, labelForRange } from '../components/DateRangePicker'
import DeltaBadge        from '../components/DeltaBadge'
import StackedColumnChart from '../components/charts/StackedColumnChart'
import InflowOutflowChart from '../components/charts/InflowOutflowChart'
import InflowOutflowTable from '../components/charts/InflowOutflowTable'
import MiniPieChart      from '../components/charts/MiniPieChart'
import ComparisonBarChart from '../components/charts/ComparisonBarChart'
import PeriodOverlayChart from '../components/charts/PeriodOverlayChart'
import GenerateDeckModal from '../components/GenerateDeckModal'
import { dashboardExportUrl } from '../api'
import {
  Card as KoneCard, MetricCard, SegmentCard, stickyFilterCard,
  activeFilterPillStyle, INTER, KONE_FONT, NPS_BUCKET_STYLES, cardHeadingStyle,
} from '../components/KoneUI'

// The comparison period's colour. KONE orange rather than the near-miss that
// was here, so the two periods read as brand colours and not as a chart's own.
const COMPARE = '#FF5F28'
const pct = (n, of) => (of ? `${Math.round((n / of) * 100)}% of all requests` : null)

function useRefetch(fn, set, onErr, deps) {
  const ref = useRef(0)
  useEffect(() => {
    const id = ++ref.current
    fn().then((d) => { if (id === ref.current) set(d) }).catch(onErr)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps)
}

// Sum a stacked row's sub-category columns into one total.
const rowTotal = (row, subCats) => subCats.reduce((s, sc) => s + (row[sc] || 0), 0)

const INIT_FILTERS = { assigned_to: '', team: '', area: '', sub_category: '' }
const EMPTY_STACK = { rows: [], sub_categories: [] }

export default function DashboardPage({ sessionId, onSessionExpired, onOpenExperimental, runGatedAction }) {
  const [overview,    setOverview]    = useState(null)
  const [hubHealth,   setHubHealth]   = useState(null)
  const [byArea,      setByArea]      = useState([])
  const [byAssignee,  setByAssignee]  = useState([])
  const [byTeam,      setByTeam]      = useState(EMPTY_STACK)
  const [byCreator,   setByCreator]   = useState(EMPTY_STACK)
  const [monthly,     setMonthly]     = useState(EMPTY_STACK)
  const [inflowOutflow, setInflowOutflow] = useState([])

  const [filters, setFilters] = useState(INIT_FILTERS)
  const [range,   setRange]   = useState({ from: '', to: '' })
  const [groupBy, setGroupBy] = useState('week')

  // ── Period comparison (opt-in; everything above works unchanged when off) ──
  const [compareEnabled, setCompareEnabled] = useState(false)
  const [compareRange,   setCompareRange]   = useState({ from: '', to: '' })
  const [hubHealthB,   setHubHealthB]   = useState(null)
  const [byAreaB,      setByAreaB]      = useState([])
  const [byAssigneeB,  setByAssigneeB]  = useState([])
  const [byTeamB,      setByTeamB]      = useState(EMPTY_STACK)
  const [byCreatorB,   setByCreatorB]   = useState(EMPTY_STACK)
  const [monthlyB,     setMonthlyB]     = useState(EMPTY_STACK)
  const [inflowOutflowB, setInflowOutflowB] = useState([])

  const onErr = useCallback((err) => { if (err.sessionExpired) onSessionExpired() }, [onSessionExpired])

  // ── Monthly sharing deck — pulls the currently-selected date range, opens a
  // review popup for the editorial content (key requests, stories, updates,
  // way forward) that ticket data can't answer on its own.
  const [deckError,     setDeckError]     = useState('')
  const [deckModalOpen, setDeckModalOpen] = useState(false)

  const openDeckModal = useCallback(() => {
    if (!range.from || !range.to) {
      setDeckError('Pick a date range above first — the deck reports on a specific period.')
      return
    }
    setDeckError('')
    setDeckModalOpen(true)
  }, [range.from, range.to])

  const handleGenerateDeckClick = useCallback(() => {
    setDeckError('')
    runGatedAction ? runGatedAction(openDeckModal) : openDeckModal()
  }, [runGatedAction, openDeckModal])

  const onFilter = useCallback((key, val) => {
    if (key === '__reset__') { setFilters(INIT_FILTERS); return }
    setFilters((f) => ({ ...f, [key]: val }))
  }, [])

  useEffect(() => {
    getOverview(sessionId).then(setOverview).catch(onErr)
  }, [sessionId, onErr])

  const fDeps = [range.from, range.to, JSON.stringify(filters)]

  useRefetch(() => getHubHealth(sessionId, range.from, range.to, filters),   setHubHealth,   onErr, fDeps)
  useRefetch(() => getByArea(sessionId, range.from, range.to, filters),      setByArea,      onErr, fDeps)
  useRefetch(() => getByAssignee(sessionId, range.from, range.to, filters),  setByAssignee,  onErr, fDeps)
  useRefetch(() => getStackedByTeam(sessionId, range.from, range.to, filters),          setByTeam,    onErr, fDeps)
  useRefetch(() => getStackedByCreator(sessionId, range.from, range.to, filters, 15),   setByCreator, onErr, fDeps)
  useRefetch(() => getMonthlyStacked(sessionId, range.from, range.to, filters), setMonthly,  onErr, fDeps)
  useRefetch(() => getInflowOutflow(sessionId, range.from, range.to, groupBy, filters), setInflowOutflow, onErr,
    [...fDeps, groupBy])

  // Comparison-period fetches — only hit the API while comparison is on
  const cDeps = [compareEnabled, compareRange.from, compareRange.to, JSON.stringify(filters)]
  useRefetch(() => compareEnabled ? getHubHealth(sessionId, compareRange.from, compareRange.to, filters) : Promise.resolve(null),
    setHubHealthB, onErr, cDeps)
  useRefetch(() => compareEnabled ? getByArea(sessionId, compareRange.from, compareRange.to, filters) : Promise.resolve([]),
    setByAreaB, onErr, cDeps)
  useRefetch(() => compareEnabled ? getByAssignee(sessionId, compareRange.from, compareRange.to, filters) : Promise.resolve([]),
    setByAssigneeB, onErr, cDeps)
  useRefetch(() => compareEnabled ? getStackedByTeam(sessionId, compareRange.from, compareRange.to, filters) : Promise.resolve(EMPTY_STACK),
    setByTeamB, onErr, cDeps)
  useRefetch(() => compareEnabled ? getStackedByCreator(sessionId, compareRange.from, compareRange.to, filters, 15) : Promise.resolve(EMPTY_STACK),
    setByCreatorB, onErr, cDeps)
  useRefetch(() => compareEnabled ? getMonthlyStacked(sessionId, compareRange.from, compareRange.to, filters) : Promise.resolve(EMPTY_STACK),
    setMonthlyB, onErr, cDeps)
  useRefetch(() => compareEnabled ? getInflowOutflow(sessionId, compareRange.from, compareRange.to, groupBy, filters) : Promise.resolve([]),
    setInflowOutflowB, onErr, [...cDeps, groupBy])

  const closedCompleted = hubHealth?.closed_completed ?? 0
  const closedRejected  = hubHealth?.closed_rejected  ?? 0
  const totalAll      = hubHealth?.total       ?? overview?.total_all ?? 0
  const inPipeline    = hubHealth?.in_pipeline ?? overview?.total_active ?? 0
  const uniqueTickets = hubHealth?.unique      ?? totalAll
  const dependency    = hubHealth?.dependency  ?? 0

  const closedCompletedB = hubHealthB?.closed_completed ?? 0
  const closedRejectedB  = hubHealthB?.closed_rejected  ?? 0
  const totalAllB      = hubHealthB?.total       ?? 0
  const inPipelineB    = hubHealthB?.in_pipeline ?? 0
  const uniqueTicketsB = hubHealthB?.unique      ?? totalAllB
  const dependencyB    = hubHealthB?.dependency  ?? 0

  // Whatever is narrowing the page, echoed under the title as pills — the
  // same cue the other two tabs give, so a filtered page never looks like
  // the whole picture.
  const activeFilters = Object.values(filters).filter(Boolean)

  const labelA = compareEnabled ? labelForRange(range.from, range.to) : null
  const labelB = compareEnabled ? labelForRange(compareRange.from, compareRange.to) : null
  const comparing = compareEnabled && (compareRange.from || compareRange.to)

  // Inflow/Outflow aggregate comparison stats
  const sumField = (arr, f) => arr.reduce((s, r) => s + (r[f] || 0), 0)
  const totalInA = sumField(inflowOutflow, 'inflow')
  const totalOutA = sumField(inflowOutflow, 'outflow')
  const totalInB = sumField(inflowOutflowB, 'inflow')
  const totalOutB = sumField(inflowOutflowB, 'outflow')
  const rateA = totalInA > 0 ? Math.round(totalOutA / totalInA * 1000) / 10 : null
  const rateB = totalInB > 0 ? Math.round(totalOutB / totalInB * 1000) / 10 : null

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>

      {/* Header — the same shape User Activity and Feedback open with: the
          page's name, whatever is filtering it, and the period on the right. */}
      <div style={{ display: 'flex', alignItems: 'flex-end',
                    justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
        <div>
          <h2 style={{ fontSize: 22, fontWeight: 800, color: '#141414', margin: 0,
                       letterSpacing: '-0.02em', fontFamily: INTER }}>Dashboard</h2>
          {activeFilters.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 6 }}>
              {activeFilters.map(v => (
                <span key={v} style={activeFilterPillStyle}>{v}</span>
              ))}
            </div>
          )}
        </div>
        <span style={{ fontSize: 12, fontWeight: 700, color: '#1450f5', background: '#eef3fe',
                       borderRadius: 8, padding: '5px 12px', fontFamily: INTER }}>
          {(labelForRange(range.from, range.to) || 'All time').toUpperCase()}
          {totalAll ? ` · ${totalAll.toLocaleString()} REQUESTS` : ''}
        </span>
      </div>

      {/* Filters — govern every component on this page */}
      <div style={stickyFilterCard}>
        <DashboardFilters overview={overview} filters={filters} range={range} onFilter={onFilter} onRange={setRange} />
      </div>

      {/* Period comparison. Off, it is one button and gets no card — an empty
          panel holding a single control reads as something failing to load. */}
      <div style={{
        background: compareEnabled ? (comparing ? '#eef3fe' : '#fff') : 'transparent',
        borderRadius: 12, marginTop: -8,
        border: compareEnabled ? `1px solid ${comparing ? '#c7d7fd' : '#e8e2d6'}` : 'none',
        padding: compareEnabled ? '10px 16px' : 0,
        display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
      }}>
        <button
          onClick={() => setCompareEnabled((v) => !v)}
          style={{
            display: 'flex', alignItems: 'center', gap: 6,
            padding: '6px 12px', fontSize: 12, fontWeight: 700, cursor: 'pointer',
            borderRadius: 8, border: `1px solid ${compareEnabled ? '#1450f5' : '#e8e2d6'}`,
            background: compareEnabled ? '#1450f5' : '#fff',
            color: compareEnabled ? '#fff' : '#404040',
            fontFamily: INTER,
          }}
        >
          <CompareIcon />
          {compareEnabled ? 'Comparing periods' : 'Compare periods'}
        </button>

        {compareEnabled && (<>
          <span style={{ fontSize: 12, color: '#6e6e6e', fontWeight: 600, fontFamily: INTER }}>
            {labelForRange(range.from, range.to)}{' '}
            <span style={{ color: '#9c9c9c', fontWeight: 400 }}>vs</span>
          </span>
          <PeriodPickerButton
            dateFrom={compareRange.from} dateTo={compareRange.to}
            onChange={(from, to) => setCompareRange({ from, to })}
            placeholder="Pick a period to compare"
          />
          {comparing && (
            <span style={{ fontSize: 11, color: '#1450f5', fontWeight: 600,
                           fontFamily: INTER }}>
              Every card and chart below now shows both periods.
            </span>
          )}
        </>)}
      </div>

      {/* KPI row — the three totals. The states below get the tinted triad
          instead, the way User Activity splits its counts from its segments. */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12 }}>
        <MetricCard label="Total Tickets" value={totalAll?.toLocaleString()}
                    sub="Every request raised in range"
                    footer={<Cmp current={totalAll} previous={comparing ? totalAllB : null} />} />
        <MetricCard label="Unique Tickets" value={uniqueTickets?.toLocaleString()}
                    sub="Distinct ticket numbers, duplicates collapsed"
                    footer={<Cmp current={uniqueTickets} previous={comparing ? uniqueTicketsB : null} />} />
        <MetricCard label="Dependency" value={dependency?.toLocaleString()}
                    sub="Held up by somebody outside the hub"
                    footer={<Cmp current={dependency} previous={comparing ? dependencyB : null} />} />
      </div>

      {/* The three states, in the sentiment triad the other tabs use for their
          own segments — finished, still moving, turned down. */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12 }}>
        <SegmentCard label="Closed Completed" value={closedCompleted?.toLocaleString()}
                     tone={NPS_BUCKET_STYLES.promoter}
                     sub={comparing ? `vs ${closedCompletedB.toLocaleString()} last period`
                       : pct(closedCompleted, totalAll)} />
        <SegmentCard label="In Pipeline" value={inPipeline?.toLocaleString()}
                     tone={NPS_BUCKET_STYLES.passive}
                     sub={comparing ? `vs ${inPipelineB.toLocaleString()} last period`
                       : pct(inPipeline, totalAll)} />
        <SegmentCard label="Closed Rejected" value={closedRejected?.toLocaleString()}
                     tone={NPS_BUCKET_STYLES.detractor}
                     sub={comparing ? `vs ${closedRejectedB.toLocaleString()} last period`
                       : pct(closedRejected, totalAll)} />
      </div>

      {/* Hub Health */}
      <Card title="Hub Health" subtitle="Live ticket state distribution" accent="#1450f5" icon={<PulseIcon />}>
        {comparing ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            <div>
              <PeriodTag color="#1450f5" label={labelA} />
              <div style={{ marginTop: 8 }}><HubHealthBar data={hubHealth} /></div>
            </div>
            <div style={{ borderTop: '1px solid #f1ede3', paddingTop: 16 }}>
              <PeriodTag color={COMPARE} label={labelB} />
              <div style={{ marginTop: 8 }}><HubHealthBar data={hubHealthB} /></div>
            </div>
          </div>
        ) : (
          <HubHealthBar data={hubHealth} />
        )}
      </Card>

      {/* Inflow vs Outflow */}
      <Card title="Inflow vs Outflow" subtitle="Ticket creation vs resolution — positive net means backlog is growing" accent="#1450f5" icon={<TrendIcon />}
        controls={!comparing && (
          <div style={{ display: 'flex', borderRadius: 8, border: '1px solid #e8e2d6', overflow: 'hidden' }}>
            {['week', 'month'].map(g => (
              <button key={g} onClick={() => setGroupBy(g)} style={{
                padding: '5px 12px', fontSize: 12, fontWeight: 600, border: 'none', cursor: 'pointer',
                fontFamily: INTER,
                background: groupBy === g ? '#1450f5' : '#fff',
                color: groupBy === g ? '#fff' : '#6e6e6e',
              }}>
                {g === 'week' ? 'Weekly' : 'Monthly'}
              </button>
            ))}
          </div>
        )}>
        {comparing ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12 }}>
              <CompareStat label="Total Inflow"  valueA={totalInA}  valueB={totalInB}  labelA={labelA} labelB={labelB} />
              <CompareStat label="Total Outflow" valueA={totalOutA} valueB={totalOutB} labelA={labelA} labelB={labelB} />
              <CompareStat label="Resolution Rate" valueA={rateA} valueB={rateB} unit="%" labelA={labelA} labelB={labelB} />
            </div>
            <div>
              <SectionLabel>Inflow (Created) — aligned by week within period</SectionLabel>
              <PeriodOverlayChart
                seriesA={inflowOutflow.map(p => ({ label: p.label, value: p.inflow }))}
                seriesB={inflowOutflowB.map(p => ({ label: p.label, value: p.inflow }))}
                labelA={labelA} labelB={labelB} unitLabel="Week"
              />
            </div>
            <div>
              <SectionLabel>Outflow (Closed) — aligned by week within period</SectionLabel>
              <PeriodOverlayChart
                seriesA={inflowOutflow.map(p => ({ label: p.label, value: p.outflow }))}
                seriesB={inflowOutflowB.map(p => ({ label: p.label, value: p.outflow }))}
                labelA={labelA} labelB={labelB} unitLabel="Week"
              />
            </div>
          </div>
        ) : (<>
          <InflowOutflowChart data={inflowOutflow} noDateCols={overview != null && inflowOutflow.length === 0} />
          <InflowOutflowTable data={inflowOutflow} filters={filters} />
        </>)}
      </Card>

      {/* Row 1: Tickets by User + Tickets by Area */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 16 }}>
        <Card title="Tickets by User" subtitle={comparing ? `${labelA} vs ${labelB}` : 'Volume per specialist'} accent="#1450f5" icon={<UserIcon />}>
          {comparing
            ? <ComparisonBarChart dataA={byAssignee} dataB={byAssigneeB} labelKey="assigned_to" labelA={labelA} labelB={labelB} />
            : <MiniPieChart data={byAssignee} labelKey="assigned_to" />}
        </Card>
        <Card title="Tickets by Area" subtitle={comparing ? `${labelA} vs ${labelB}` : 'Volume per area'} accent="#a8336b" icon={<MapIcon />}>
          {comparing
            ? <ComparisonBarChart dataA={byArea} dataB={byAreaB} labelKey="area" labelA={labelA} labelB={labelB} />
            : <MiniPieChart data={byArea} labelKey="area" />}
        </Card>
      </div>

      {/* Row 2: Tickets by Team + Tickets by Requested By */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 16 }}>
        <Card title="Tickets by Team" subtitle={comparing ? `${labelA} vs ${labelB}` : 'Ticket volume over time · stacked by sub-category'} accent="#b87d00" icon={<TeamIcon />}>
          {comparing
            ? <ComparisonBarChart
                dataA={byTeam.rows.map(r => ({ team: r.team, count: rowTotal(r, byTeam.sub_categories) }))}
                dataB={byTeamB.rows.map(r => ({ team: r.team, count: rowTotal(r, byTeamB.sub_categories) }))}
                labelKey="team" labelA={labelA} labelB={labelB} />
            : <StackedColumnChart data={byTeam} xKey="team" height={300} />}
        </Card>
        <Card title="Tickets by Requested By" subtitle={comparing ? `${labelA} vs ${labelB}` : 'Top 15 requestors · stacked by sub-category'} accent="#0d7f9e" icon={<InboxIcon />}>
          {comparing
            ? <ComparisonBarChart
                dataA={byCreator.rows.map(r => ({ ticket_creator: r.ticket_creator, count: rowTotal(r, byCreator.sub_categories) }))}
                dataB={byCreatorB.rows.map(r => ({ ticket_creator: r.ticket_creator, count: rowTotal(r, byCreatorB.sub_categories) }))}
                labelKey="ticket_creator" labelA={labelA} labelB={labelB} />
            : <StackedColumnChart data={byCreator} xKey="ticket_creator" height={300} />}
        </Card>
      </div>

      {/* Row 3: Monthly Trend */}
      <Card title="Monthly Inflow Trend" subtitle={comparing ? `${labelA} vs ${labelB} — aligned by month within period` : 'Ticket creation over time · stacked by sub-category'} accent="#0d7f9e" icon={<TrendIcon />}>
        {comparing
          ? <PeriodOverlayChart
              seriesA={monthly.rows.map(r => ({ label: r.label, value: rowTotal(r, monthly.sub_categories) }))}
              seriesB={monthlyB.rows.map(r => ({ label: r.label, value: rowTotal(r, monthlyB.sub_categories) }))}
              labelA={labelA} labelB={labelB} unitLabel="Month" height={320} />
          : <StackedColumnChart data={monthly} xKey="label" height={320} />}
      </Card>

      {/* Download — the period, as a workbook ──────────────────────────────
           Sixteen sheets of what this page shows, scoped to exactly the dates
           and filters it is showing. An export that quietly covered something
           else would be worse than none: somebody would put it in a deck. */}
      <div style={{
        background: '#f3eee6', borderRadius: 12, padding: '18px 20px',
        display: 'flex', alignItems: 'center', justifyContent: 'space-between',
        gap: 16, flexWrap: 'wrap',
      }}>
        <div>
          <h3 style={{ ...cardHeadingStyle('#141414'), fontSize: 14, fontWeight: 700,
                       margin: 0, textTransform: 'none' }}>Download this period</h3>
          <p style={{ fontSize: 12, color: '#6e6e6e', margin: '4px 0 0', fontFamily: INTER }}>
            Created and closed, by area, frontline, service, specialist and requester,
            plus SLA, turnaround, ageing, estimated effort and every ticket —
            for {labelForRange(range.from, range.to) || 'all time'}
            {activeFilters.length > 0 && ` · ${activeFilters.join(' · ')}`}.
          </p>
        </div>
        <a href={sessionId ? dashboardExportUrl(sessionId, {
             dateFrom: range.from, dateTo: range.to, filters,
           }) : undefined}
           style={{
             background: '#1450f5', color: '#fff', border: 'none', borderRadius: 8,
             padding: '9px 18px', fontSize: 13, fontWeight: 700, cursor: 'pointer',
             fontFamily: INTER, whiteSpace: 'nowrap', textDecoration: 'none',
             display: 'flex', alignItems: 'center', gap: 6,
           }}>
          Download Excel
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor"
               strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
            <path d="M12 3v13"/><polyline points="7 11 12 16 17 11"/><path d="M5 21h14"/>
          </svg>
        </a>
      </div>

      {/* Experimental Reports */}
      <div style={{
        background: '#f3eee6', borderRadius: 12, padding: '18px 20px',
        display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap',
      }}>
        <div>
          <h3 style={{ ...cardHeadingStyle('#141414'), fontSize: 14, fontWeight: 700,
                       margin: 0, textTransform: 'none' }}>Experimental Reports</h3>
          <p style={{ fontSize: 12, color: '#6e6e6e', margin: '4px 0 0', fontFamily: INTER }}>
            Service 2, SLA &amp; Time, the 3D Board, Growth &amp; Capacity, Priority Tracker, Analytics, Bandwidth, Insights and Utility Rate — everything kept out of the main navigation.
          </p>
        </div>
        <button
          onClick={onOpenExperimental}
          style={{
            background: '#1450f5', color: '#fff', border: 'none', borderRadius: 8,
            padding: '9px 18px', fontSize: 13, fontWeight: 700, cursor: 'pointer',
            fontFamily: INTER, whiteSpace: 'nowrap',
            display: 'flex', alignItems: 'center', gap: 6,
          }}
        >
          Open Experimental Reports
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
            <line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>
          </svg>
        </button>
      </div>

      {/* Monthly sharing deck */}
      <div style={{
        background: '#f3eee6', borderRadius: 12, padding: '18px 20px',
        display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap',
      }}>
        <div>
          <h3 style={{ ...cardHeadingStyle('#141414'), fontSize: 14, fontWeight: 700,
                       margin: 0, textTransform: 'none' }}>Generate Monthly Deck</h3>
          <p style={{ fontSize: 12, color: '#6e6e6e', margin: '4px 0 0', fontFamily: INTER }}>
            Fills the KPIs, requests and feedback highlights for the selected period ({labelForRange(range.from, range.to) || 'pick a range above'}) into the Marketing Hub sharing template.
          </p>
          {deckError && <p style={{ fontSize: 12, color: '#a8336b', margin: '6px 0 0',
                                    fontWeight: 600, fontFamily: INTER }}>{deckError}</p>}
        </div>
        <button
          onClick={handleGenerateDeckClick}
          style={{
            background: '#1450f5', color: '#fff', border: 'none', borderRadius: 8,
            padding: '9px 18px', fontSize: 13, fontWeight: 700, cursor: 'pointer',
            fontFamily: INTER, whiteSpace: 'nowrap',
            display: 'flex', alignItems: 'center', gap: 6,
          }}
        >
          Generate Monthly Deck
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
            <path d="M12 3v13"/><polyline points="7 11 12 16 17 11"/><path d="M5 21h14"/>
          </svg>
        </button>
      </div>

      {deckModalOpen && (
        <GenerateDeckModal
          sessionId={sessionId}
          dateFrom={range.from}
          dateTo={range.to}
          periodLabel={labelForRange(range.from, range.to) || `${range.from} – ${range.to}`}
          onClose={() => setDeckModalOpen(false)}
          onSessionExpired={onSessionExpired}
        />
      )}

    </div>
  )
}

// ── Card ──────────────────────────────────────────────────────────────

// Dashboard sections used to carry a coloured left stripe and an icon; the
// Feedback and User Activity tabs don't, so absorb those props and render the
// shared card — one card treatment across the whole app.
function Card({ title, subtitle, accent, icon, controls, children }) {
  return <KoneCard title={title} subtitle={subtitle} controls={controls}>{children}</KoneCard>
}

// Period-comparison delta for a metric card, sitting on the blue surface.
function Cmp({ current, previous }) {
  if (previous == null || current == null) return null
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
      <span style={{ fontSize: 11, color: 'rgba(255,255,255,0.75)', fontFamily: INTER }}>
        vs {previous.toLocaleString()}
      </span>
      <DeltaBadge current={current} previous={previous} size="sm" />
    </div>
  )
}

// ── Comparison helpers ──────────────────────────────────────────────────

function PeriodTag({ color, label }) {
  return (
    <span style={{
      display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 11, fontWeight: 700,
      color, background: `${color}15`, borderRadius: 6, padding: '3px 9px',
      fontFamily: INTER,
    }}>
      <span style={{ width: 7, height: 7, borderRadius: '50%', background: color }} />
      {label}
    </span>
  )
}

function SectionLabel({ children }) {
  return (
    <div style={{ ...cardHeadingStyle('#6e6e6e'), fontSize: 10, marginBottom: 6,
                  textTransform: 'none', letterSpacing: 0 }}>{children}</div>
  )
}

function CompareStat({ label, valueA, valueB, unit = '', labelA, labelB }) {
  return (
    <div style={{ background: '#faf8f3', border: '1px solid #f1ede3', borderRadius: 10, padding: '12px 14px' }}>
      <div style={cardHeadingStyle('#6e6e6e')}>{label}</div>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, marginTop: 6 }}>
        <span style={{ fontSize: 22, fontWeight: 700, color: '#1450f5', fontFamily: KONE_FONT }}>
          {valueA ?? '—'}{valueA != null ? unit : ''}
        </span>
        <span style={{ fontSize: 12, color: '#9c9c9c', fontFamily: INTER }}>vs</span>
        <span style={{ fontSize: 22, fontWeight: 700, color: COMPARE, fontFamily: KONE_FONT }}>
          {valueB ?? '—'}{valueB != null ? unit : ''}
        </span>
        <DeltaBadge current={valueB} previous={valueA} size="sm" />
      </div>
      <div style={{ fontSize: 10, color: '#9c9c9c', marginTop: 4, fontFamily: INTER }}>
        {labelA} → {labelB}
      </div>
    </div>
  )
}

// ── Icons (14×14 SVG) ─────────────────────────────────────────────────

const I = (d) => () => <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">{d}</svg>

const PulseIcon   = I(<><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></>)
const MapIcon     = I(<><polygon points="1 6 1 22 8 18 16 22 23 18 23 2 16 6 8 2 1 6"/><line x1="8" y1="2" x2="8" y2="18"/><line x1="16" y1="6" x2="16" y2="22"/></>)
const TeamIcon    = I(<><path d="M17 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 00-3-3.87"/><path d="M16 3.13a4 4 0 010 7.75"/></>)
const UserIcon    = I(<><path d="M20 21v-2a4 4 0 00-4-4H8a4 4 0 00-4 4v2"/><circle cx="12" cy="7" r="4"/></>)
const TrendIcon   = I(<><polyline points="23 6 13.5 15.5 8.5 10.5 1 18"/><polyline points="17 6 23 6 23 12"/></>)
const InboxIcon   = I(<><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11L2 12v6a2 2 0 002 2h16a2 2 0 002-2v-6l-3.45-6.89A2 2 0 0016.76 4H7.24a2 2 0 00-1.79 1.11z"/></>)
const CompareIcon = I(<><path d="M8 3L4 7l4 4"/><path d="M4 7h16"/><path d="M16 21l4-4-4-4"/><path d="M20 17H4"/></>)
