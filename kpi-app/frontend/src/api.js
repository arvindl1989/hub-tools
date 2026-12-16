import axios from 'axios'

const client = axios.create({ baseURL: (import.meta.env.VITE_API_URL ?? '') + '/api' })

// ── The report scope ─────────────────────────────────────────────────────────
// The Experimental Reports section has one filter bar for ten pages, each of
// which makes its own calls — twenty-five of them between them. Threading the
// filters through every one was how they came to disagree in the first place:
// a page could be showing a quarter and one frontline while half its columns
// answered for the whole estate and all of time, and nothing on screen said
// which.
//
// So the section sets the scope once and the client attaches it. Deliberately
// narrow: it applies only to session endpoints, only while the section that
// set it is mounted, and never overrides a parameter the caller passed. A page
// that wants an unfiltered denominator still gets one by asking for it.
let reportScope = {}

export function setReportScope(scope) {
  reportScope = Object.fromEntries(
    Object.entries(scope || {}).filter(([, v]) => v !== '' && v != null))
}
export function clearReportScope() { reportScope = {} }

client.interceptors.request.use((config) => {
  const keys = Object.keys(reportScope)
  if (!keys.length || !config.url?.includes('/sessions/')) return config
  const given = config.params || {}
  // The caller wins. An explicit empty string is a decision too — it means
  // "all of them" — so only a key that is absent is filled in.
  config.params = { ...reportScope, ...given }
  for (const k of keys) if (k in given) config.params[k] = given[k]
  return config
})

client.interceptors.response.use(
  (r) => r,
  (err) => {
    if (err.response?.status === 404 && err.config.url?.includes('/sessions/')) {
      const e = new Error('SESSION_EXPIRED')
      e.sessionExpired = true
      return Promise.reject(e)
    }
    return Promise.reject(err)
  }
)

export async function uploadFromSheetUrl(sheetUrl, onProgress, { refresh = false } = {}) {
  onProgress?.(10)
  // Route through the backend proxy to avoid CORS/redirect issues
  const res = await fetch(`/api/tickets${refresh ? '?refresh=true' : ''}`, { cache: 'no-cache' })
  if (!res.ok) {
    // The backend already knows WHY the upstream failed; a bare status code
    // hides that (a dead Apps Script deployment read as an unexplained 502).
    let detail = `HTTP ${res.status}`
    try { detail = (await res.json())?.detail || detail } catch { /* not JSON */ }
    throw new Error(detail)
  }
  const rows = await res.json()
  if (!Array.isArray(rows)) throw new Error('Apps Script did not return a JSON array.')
  onProgress?.(50)
  const { data } = await client.post('/upload-json', { rows, source_label: 'Google Sheet' }, {
    onUploadProgress: (e) => onProgress?.(50 + Math.round((e.loaded * 100) / (e.total || 1)) / 2),
  })
  // Sync provenance travels with the payload so the header can show how fresh
  // the data really is — and flag when Google is down and we're on a cached copy.
  return {
    ...data,
    sheetFetchedAt: res.headers.get('X-Sheet-Fetched-At') || null,
    sheetStale:     res.headers.get('X-Sheet-Stale') === 'true',
    sheetError:     res.headers.get('X-Sheet-Error') || null,
  }
}

export async function uploadFile(file, onProgress) {
  const form = new FormData()
  form.append('file', file)
  const { data } = await client.post('/upload', form, {
    onUploadProgress: (e) => onProgress?.(Math.round((e.loaded * 100) / e.total)),
  })
  return data
}

export async function getOverview(sid, assigned_to = '', team = '', area = '', sub_category = '', date_from = '', date_to = '') {
  const { data } = await client.get(`/sessions/${sid}/overview`, {
    params: _clean({ assigned_to, team, area, sub_category, date_from, date_to }),
  })
  return data
}

export async function getMonthlyCreated(sid) {
  const { data } = await client.get(`/sessions/${sid}/monthly-created`)
  return data
}

export async function getWeeklyComparison(sid) {
  const { data } = await client.get(`/sessions/${sid}/weekly-comparison`)
  return data
}

export async function getWeeklyByAssignee(sid, assignees = []) {
  const params = assignees.length ? { assignees: assignees.join(',') } : {}
  const { data } = await client.get(`/sessions/${sid}/weekly-by-assignee`, { params })
  return data
}

export async function getByArea(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/by-area`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getByTeam(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/by-team`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getByAssignee(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/by-assignee`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getByCreator(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/by-creator`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export function getInflowOutflowExportUrl(sid, dateFrom, dateTo, groupBy = 'week', dimFilters = {}) {
  const clean = Object.fromEntries(
    Object.entries({ date_from: dateFrom, date_to: dateTo, group_by: groupBy, ...dimFilters })
      .filter(([, v]) => v != null && v !== '')
  )
  return `/api/sessions/${sid}/inflow-outflow/export?${new URLSearchParams(clean)}`
}

export async function getInflowOutflow(sid, dateFrom, dateTo, groupBy = 'week', dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/inflow-outflow`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, group_by: groupBy, ...dimFilters }),
  })
  return data
}

export async function getInflowOutflowProjections(sid, groupBy = 'week', forecastPeriods = 12, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/inflow-outflow/projections`, {
    params: _clean({ group_by: groupBy, forecast_periods: forecastPeriods, ...dimFilters }),
  })
  return data
}

export async function getSlaPerformance(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/sla-performance`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getSlaTickets(sid, dateFrom, dateTo, dimFilters = {}, status = '') {
  const { data } = await client.get(`/sessions/${sid}/sla-tickets`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, status, ...dimFilters }),
  })
  return data
}

export async function getResolutionTime(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/resolution-time`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

function _clean(obj) {
  return Object.fromEntries(Object.entries(obj).filter(([, v]) => v != null && v !== ''))
}

export async function getPriority(sid, filters = {}) {
  const { data } = await client.get(`/sessions/${sid}/priority`, { params: filters })
  return data
}

// Triggers a browser download of the filled-in Marketing Hub monthly-sharing
// deck for the given date range. Uses a blob fetch (not a plain <a href>)
// so a validation error (e.g. no date range picked) surfaces as a real
// message instead of a broken download. `overrides` carries the editorial
// content picked in the review popup — key requests, stories, updates,
// way forward — see MarketingDeckBody on the backend.
export async function getMarketingDeckCandidates(sid, dateFrom, dateTo) {
  const { data } = await client.get(`/sessions/${sid}/marketing-deck/candidates`, {
    params: { date_from: dateFrom, date_to: dateTo },
  })
  return data
}

export async function downloadMarketingDeck(sid, dateFrom, dateTo, overrides = {}) {
  let res
  try {
    res = await client.post(`/sessions/${sid}/marketing-deck`, {
      date_from: dateFrom, date_to: dateTo, ...overrides,
    }, {
      responseType: 'blob',
    })
  } catch (err) {
    if (err.response?.data instanceof Blob) {
      const text = await err.response.data.text()
      let detail = 'Could not generate the deck.'
      try { detail = JSON.parse(text).detail || detail } catch { /* not JSON */ }
      throw new Error(detail)
    }
    throw err
  }
  const cd = res.headers['content-disposition'] || ''
  const match = cd.match(/filename="?([^"]+)"?/)
  const filename = match ? match[1] : 'Marketing_Hub_Monthly_Sharing.pptx'
  const url = URL.createObjectURL(res.data)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
}

export function getExportUrl(sid, format = 'csv', filters = {}) {
  const clean = Object.fromEntries(Object.entries(filters).filter(([, v]) => v))
  const params = new URLSearchParams({ format, ...clean })
  return `/api/sessions/${sid}/export?${params}`
}

export async function getTeamPerformance(sid, dateFrom, dateTo) {
  const { data } = await client.get(`/sessions/${sid}/team-performance`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo }),
  })
  return data
}

export async function getBacklogAge(sid) {
  const { data } = await client.get(`/sessions/${sid}/backlog-age`)
  return data
}

export async function getHubHealth(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/hub-health`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getStackedByArea(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/stacked-by-area`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getStackedByTeam(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/stacked-by-team`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getStackedByCreator(sid, dateFrom, dateTo, dimFilters = {}, topN = 20) {
  const { data } = await client.get(`/sessions/${sid}/stacked-by-creator`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, top_n: topN, ...dimFilters }),
  })
  return data
}

export async function getResolvedBySpecialist(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/resolved-by-specialist`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getMonthlyStacked(sid, dateFrom, dateTo, dimFilters = {}) {
  const { data } = await client.get(`/sessions/${sid}/monthly-stacked`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...dimFilters }),
  })
  return data
}

export async function getWeeklyStacked(sid, dateCol = 'created_date', dateFrom, dateTo, dimFilters = {}, limit = 26) {
  const { data } = await client.get(`/sessions/${sid}/weekly-stacked`, {
    params: _clean({ date_col: dateCol, date_from: dateFrom, date_to: dateTo, limit, ...dimFilters }),
  })
  return data
}

export async function getUserActivity(sid, {
  dateFrom, dateTo, assignedTo, team, area, subCategory,
} = {}) {
  const { data } = await client.get(`/sessions/${sid}/user-activity`, {
    params: _clean({
      date_from: dateFrom, date_to: dateTo, assigned_to: assignedTo,
      team, area, sub_category: subCategory,
    }),
  })
  return data
}

export async function getUserMetrics(sid, {
  dateFrom, dateTo, assignedTo, team, area, subCategory, topN,
} = {}) {
  const { data } = await client.get(`/sessions/${sid}/user-metrics`, {
    params: _clean({
      date_from: dateFrom, date_to: dateTo, assigned_to: assignedTo,
      team, area, sub_category: subCategory, top_n: topN,
    }),
  })
  return data
}

export async function getUtilityRate(sid, dateFrom, dateTo, filters = {}) {
  const { data } = await client.get(`/sessions/${sid}/utility-rate`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, ...filters }),
  })
  return data
}

export async function getCapacitySettings() {
  const { data } = await client.get('/capacity-settings')
  return data
}

export async function updateCapacitySettings(settings) {
  const { data } = await client.put('/capacity-settings', settings)
  return data
}

export async function getBandwidth(sid) {
  const { data } = await client.get(`/sessions/${sid}/bandwidth`)
  return data
}

export async function getBandwidthRates() {
  const { data } = await client.get('/bandwidth-rates')
  return data
}

export async function updateBandwidthRates(rates) {
  const { data } = await client.put('/bandwidth-rates', rates)
  return data
}

export async function getSlaRules() {
  const { data } = await client.get('/sla-rules')
  return data
}

export async function updateSlaRules(rules) {
  const { data } = await client.put('/sla-rules', rules)
  return data
}

export async function getCadenceSettings() {
  const { data } = await client.get('/cadence-settings')
  return data
}
export async function updateCadenceSettings(settings) {
  const { data } = await client.put('/cadence-settings', settings)
  return data
}
export async function getTrainingSettings() {
  const { data } = await client.get('/training-settings')
  return data
}
export async function updateTrainingSettings(settings) {
  const { data } = await client.put('/training-settings', settings)
  return data
}

export async function getSessionDebug(sid) {
  const { data } = await client.get(`/sessions/${sid}/debug`)
  return data
}

export async function getInsights(sid, dateFrom, dateTo, subCategory = null) {
  const { data } = await client.get(`/sessions/${sid}/insights`, {
    params: _clean({ date_from: dateFrom, date_to: dateTo, sub_category: subCategory }),
    timeout: 90000,
  })
  return data
}

export async function getFeedback({
  dateFrom, dateTo, user, service, area, fl, groupBy = 'week', refresh = false, sid,
  entriesUser, entriesService,
} = {}) {
  const { data } = await client.get('/feedback', {
    params: _clean({
      date_from: dateFrom, date_to: dateTo, user, service, area, fl,
      group_by: groupBy, refresh: refresh || undefined, sid,
      entries_user: entriesUser, entries_service: entriesService,
    }),
    timeout: 45000,
  })
  return data
}

export async function getKpi3d(sid, months = 12) {
  const { data } = await client.get(`/sessions/${sid}/kpi-3d`, { params: { months } })
  return data
}

export async function getUtilisationSettings() {
  const { data } = await client.get('/utilisation-settings')
  return data
}

export async function updateUtilisationSettings(settings) {
  const { data } = await client.put('/utilisation-settings', settings)
  return data
}

export async function getGrowthForecast(sid, growth = 10, { baseYear, targetYear } = {}) {
  const { data } = await client.get(`/sessions/${sid}/growth-forecast`, {
    params: _clean({ growth, base_year: baseYear, target_year: targetYear }),
  })
  return data
}

export async function getCapacityPlan(sid, year = 2026, filters = {}) {
  const { data } = await client.get(`/sessions/${sid}/capacity-plan`, {
    params: _clean({
      year,
      assigned_to: filters.assignedTo, team: filters.team, area: filters.area,
      sub_category: filters.subCategory,
      date_from: filters.dateFrom, date_to: filters.dateTo,
    }),
  })
  return data
}

export async function getCapacityPlanSettings(year = 2026) {
  const { data } = await client.get('/capacity-plan/settings', { params: { year } })
  return data
}

export async function updateCapacityPlanSettings(body) {
  const { data } = await client.put('/capacity-plan/settings', body)
  return data
}

// The closed tickets behind one cell of the allocation table — same filters
// and same routing as the table, so what opens is what was counted.
export async function getCapacityPlanCell(sid, { year, person, service }, filters = {}) {
  const { data } = await client.get(`/sessions/${sid}/capacity-plan/tickets`, {
    params: _clean({
      year, person, service,
      assigned_to: filters.assignedTo, team: filters.team, area: filters.area,
      sub_category: filters.subCategory,
      date_from: filters.dateFrom, date_to: filters.dateTo,
    }),
  })
  return data
}

// days: a number to set the cell by hand, null to go back to the rate.
// note: why it was set, kept with the figure and cleared along with it.
export async function setCapacityManualDays({ year, person, service, days, note }) {
  const { data } = await client.put('/capacity-plan/manual',
                                    { year, person, service, days, note })
  return data
}

// ── NPI 2026 ─────────────────────────────────────────────────────────────────
// The survey stands on its own; the session id is only used to join each
// respondent to the tickets they raised, so it is optional.
export async function getNpi(sid, { area, frontline } = {}) {
  const { data } = await client.get(`/sessions/${sid || 'none'}/npi`,
                                    { params: _clean({ area, frontline }) })
  return data
}

export async function getNpiPerson(sid, name) {
  const { data } = await client.get(`/sessions/${sid || 'none'}/npi/person`,
                                    { params: { name } })
  return data
}

// The Dashboard's period as a workbook. Returned as a blob rather than JSON,
// so it is fetched here and handed to the browser as a download.
export function dashboardExportUrl(sid, { dateFrom, dateTo, filters = {} } = {}) {
  const q = new URLSearchParams(_clean({
    date_from: dateFrom, date_to: dateTo,
    assigned_to: filters.assigned_to, team: filters.team,
    area: filters.area, sub_category: filters.sub_category,
  }))
  return `${client.defaults.baseURL}/sessions/${sid}/dashboard-export?${q}`
}
