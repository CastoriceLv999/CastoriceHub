// Charts from the agent's create_chart tool (castorice_backend/agent/charts.py).
// The artifact's URI holds the chart as JSON. decodeChart checks it; chartLayout works out, in pixels
// for the card's measured width, what ChartCard.vue draws. The style: one value axis, bars at most
// 24 px thick with a rounded data end and a 2 px gap between neighbours, 2 px lines, solid 1 px
// gridlines, a legend for two or more series, and value labels only where they help (the extreme
// bar, each line's end, the shares inside a segmented bar).

export const CHART_URI_PREFIX = 'data:application/json;base64,'
export const MAX_SERIES = 8
export const SEGMENTED_MAX_PARTS = 6
const TYPES = ['bar', 'line', 'share']
const AXIS_FONT = 11
const INSIDE_FONT = 12
const BAR_MAX = 24
const GAP = 2
const RADIUS = 4
const PLOT_HEIGHT = 200
const SEGMENT_HEIGHT = 28
const HIT_MIN = 24
const DOTS_MAX_POINTS = 16
const END_LABEL_MAX_SERIES = 4
const WIDE = /[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦]/

// ---------------------------------------------------------------- reading the artifact
export function decodeChart(uri) {
  if (typeof uri !== 'string' || !uri.startsWith(CHART_URI_PREFIX)) return null
  try {
    const bytes = Uint8Array.from(atob(uri.slice(CHART_URI_PREFIX.length)), char => char.charCodeAt(0))
    return normalizeChart(JSON.parse(new TextDecoder().decode(bytes)))
  } catch {
    return null
  }
}

// The chart in the shape the card draws, or null when it cannot be drawn.
export function normalizeChart(spec) {
  if (!spec || typeof spec !== 'object' || spec.version !== 1 || !TYPES.includes(spec.chart_type)) return null
  if (!Array.isArray(spec.categories) || !spec.categories.length || !Array.isArray(spec.series)) return null
  if (!spec.series.length || spec.series.length > MAX_SERIES) return null
  const categories = spec.categories.map(label => String(label ?? ''))
  const series = spec.series.map(item => ({
    name: String(item?.name ?? ''),
    values: Array.isArray(item?.values) ? item.values.map(value => (typeof value === 'number' && Number.isFinite(value) ? value : null)) : [],
  }))
  if (series.some(item => item.values.length !== categories.length)) return null
  if (!series.some(item => item.values.some(value => value !== null))) return null
  if (spec.chart_type === 'share') {
    const values = series[0].values
    if (series.length !== 1 || values.some(value => value === null || value < 0) || !(sum(values) > 0)) return null
  }
  return { type: spec.chart_type, title: String(spec.title ?? ''), categories, series,
    unit: String(spec.unit ?? ''), caption: String(spec.caption ?? '') }
}

// ---------------------------------------------------------------- numbers and text
const numberFormats = new Map()
function numberFormat(lang, options) {
  const key = `${lang}|${JSON.stringify(options)}`
  if (!numberFormats.has(key)) numberFormats.set(key, new Intl.NumberFormat(lang, options))
  return numberFormats.get(key)
}

const sum = values => values.reduce((total, value) => total + (value ?? 0), 0)
const round = value => Math.round(value * 100) / 100
const clean = value => { const result = Number(value.toPrecision(12)); return result === 0 ? 0 : result }

export function formatValue(value, lang = 'zh-CN') {
  if (value === null || value === undefined) return '—'
  return numberFormat(lang, { maximumFractionDigits: 4 }).format(value)
}

// For labels on the chart: compact from 10,000 up, like the axis.
export function formatShort(value, lang = 'zh-CN') {
  if (Math.abs(value) < 10000) return formatValue(value, lang)
  return numberFormat(lang, { notation: 'compact', maximumFractionDigits: 2 }).format(value)
}

export function formatShare(part, total, lang = 'zh-CN') {
  return numberFormat(lang, { style: 'percent', maximumFractionDigits: 1 }).format(total > 0 ? part / total : 0)
}

// Parts given in percent are shown as given: shares recomputed from them could differ when they do not add up to 100.
const isPercent = unit => /^[%％]$/.test(unit)
function partLabel(chart, value, total, lang) {
  return isPercent(chart.unit) ? withUnit(formatValue(value, lang), chart.unit) : formatShare(value, total, lang)
}

export function withUnit(text, unit) {
  if (!unit || text === '—') return text
  if (/^[$¥€£₩₹]$/.test(unit)) return text.startsWith('-') ? `-${unit}${text.slice(1)}` : unit + text
  if (/^[%‰°℃℉]/.test(unit) || WIDE.test(unit[0])) return text + unit
  return `${text} ${unit}`
}

// An estimate for fitting labels: CJK characters are about one em wide, others a little over half.
export function textWidth(text, size = AXIS_FONT) {
  let width = 0
  for (const char of String(text)) width += WIDE.test(char) ? size : size * 0.6
  return width
}

export function fitText(text, maxWidth, size = AXIS_FONT) {
  const value = String(text)
  if (textWidth(value, size) <= maxWidth) return value
  let result = ''
  for (const char of value) {
    if (textWidth(`${result}${char}…`, size) > maxWidth) break
    result += char
  }
  return result ? `${result}…` : ''
}

// ---------------------------------------------------------------- the value axis
// Round ticks that cover [min, max]: steps of 1, 2 or 5 times a power of ten, about five of them.
export function niceScale(min, max, target = 5) {
  if (!(max > min)) {
    if (min > 0) min = 0
    else if (max < 0) max = 0
    else max = min + 1
  }
  const rough = (max - min) / target
  const power = 10 ** Math.floor(Math.log10(rough))
  const step = clean([1, 2, 5, 10].map(factor => factor * power).find(candidate => candidate >= rough * (1 - 1e-9)))
  const low = Math.floor(min / step + 1e-9) * step
  const high = Math.ceil(max / step - 1e-9) * step
  const ticks = Array.from({ length: Math.round((high - low) / step) + 1 }, (_, index) => clean(low + index * step))
  return { min: clean(low), max: clean(high), step, ticks }
}

// Axis numbers in full below 10,000 and compact on an axis that reaches it (10K, 1万), one style per axis.
export function tickFormat(scale, lang = 'zh-CN') {
  const reach = Math.max(Math.abs(scale.min), Math.abs(scale.max))
  if (reach >= 10000) {
    const compact = numberFormat(lang, { notation: 'compact', maximumFractionDigits: 2 })
    return value => compact.format(value)
  }
  const digits = scale.step >= 1 ? 0 : Math.min(6, Math.ceil(-Math.log10(scale.step) - 1e-9))
  const plain = numberFormat(lang, { minimumFractionDigits: digits, maximumFractionDigits: digits })
  return value => plain.format(value)
}

// ---------------------------------------------------------------- marks
// A column from the baseline to its value: rounded at the data end, square at the baseline.
export function columnPath(x, width, base, end) {
  const height = Math.abs(base - end)
  if (height < 0.5 || width <= 0) return ''
  const r = round(Math.min(RADIUS, width / 2, height))
  const [left, right, top] = [round(x), round(x + width), round(end)]
  if (end < base) {
    return `M${left},${round(base)}V${round(end + r)}A${r},${r} 0 0 1 ${round(x + r)},${top}H${round(x + width - r)}A${r},${r} 0 0 1 ${right},${round(end + r)}V${round(base)}Z`
  }
  return `M${left},${round(base)}V${round(end - r)}A${r},${r} 0 0 0 ${round(x + r)},${top}H${round(x + width - r)}A${r},${r} 0 0 0 ${right},${round(end - r)}V${round(base)}Z`
}

// The same for a horizontal bar.
export function barPath(y, height, base, end) {
  const length = Math.abs(end - base)
  if (length < 0.5 || height <= 0) return ''
  const r = round(Math.min(RADIUS, height / 2, length))
  const [top, bottom, tip] = [round(y), round(y + height), round(end)]
  if (end > base) {
    return `M${round(base)},${top}H${round(end - r)}A${r},${r} 0 0 1 ${tip},${round(y + r)}V${round(y + height - r)}A${r},${r} 0 0 1 ${round(end - r)},${bottom}H${round(base)}Z`
  }
  return `M${round(base)},${top}H${round(end + r)}A${r},${r} 0 0 0 ${tip},${round(y + r)}V${round(y + height - r)}A${r},${r} 0 0 0 ${round(end + r)},${bottom}H${round(base)}Z`
}

function extremeIndex(values) {
  let best = -1
  values.forEach((value, index) => {
    if (value !== null && (best < 0 || Math.abs(value) > Math.abs(values[best]))) best = index
  })
  return best
}

const emptyLayout = (kind, width, height) => ({ kind, width, height, grid: [], axis: [], ticks: [], labels: [], marks: [],
  values: [], hits: [], anchors: [], areas: [], lines: [], dots: [], blocks: [], points: [], xs: [], order: [], legend: [], horizontal: false,
  tooltipAbove: false })

// ---------------------------------------------------------------- layouts
export function chartLayout(chart, width, lang = 'zh-CN') {
  width = Math.max(240, Math.floor(width))
  if (chart.type !== 'share' && chart.categories.length === 1 && chart.series.length === 1) return statLayout(chart, lang)
  if (chart.type === 'line') return lineLayout(chart, width, lang)
  if (chart.type === 'share' && chart.categories.length <= SEGMENTED_MAX_PARTS) return segmentedLayout(chart, width, lang)
  return barLayout(chart, width, lang, chart.type === 'share')
}

// One number needs no chart.
function statLayout(chart, lang) {
  const [series] = chart.series
  return { ...emptyLayout('stat', 0, 0), label: series.name || chart.categories[0], note: series.name ? chart.categories[0] : '',
    value: withUnit(formatValue(series.values[0], lang), chart.unit) }
}

function barLayout(chart, width, lang, horizontal) {
  const { categories, series } = chart
  const values = series.flatMap(item => item.values).filter(value => value !== null)
  const scale = niceScale(Math.min(0, ...values), Math.max(0, ...values))
  const format = tickFormat(scale, lang)
  const tickTexts = scale.ticks.map(format)
  const extreme = series.length === 1 ? extremeIndex(series[0].values) : -1
  const left = Math.ceil(Math.max(...tickTexts.map(text => textWidth(text)))) + 10
  const plotWidth = width - left - 8
  const band = plotWidth / categories.length
  const widest = Math.max(...categories.map(label => textWidth(label)))
  if (horizontal || categories.length > 12 || widest > band - 6) return horizontalBarLayout(chart, width, lang, scale, tickTexts, extreme)

  const top = 20
  const height = top + PLOT_HEIGHT + 24
  const layout = emptyLayout('bar', width, height)
  const y = value => top + ((scale.max - value) / (scale.max - scale.min)) * PLOT_HEIGHT
  const base = y(0)
  const count = series.length
  const barWidth = Math.max(1, Math.min(BAR_MAX, (band * 0.72 - GAP * (count - 1)) / count))
  const groupWidth = count * barWidth + GAP * (count - 1)
  categories.forEach((label, index) => {
    const start = left + index * band + (band - groupWidth) / 2
    series.forEach((item, seriesIndex) => {
      const value = item.values[index]
      const d = value === null ? '' : columnPath(start + seriesIndex * (barWidth + GAP), barWidth, base, y(value))
      if (d) layout.marks.push({ d, series: seriesIndex, index })
    })
    const center = round(left + (index + 0.5) * band)
    layout.labels.push({ x: center, y: top + PLOT_HEIGHT + 16, text: fitText(label, band - 4), anchor: 'middle' })
    layout.hits.push({ x: round(left + index * band), y: top, width: round(band), height: PLOT_HEIGHT + 20, index })
    const tops = series.map(item => item.values[index]).filter(value => value !== null).map(y)
    layout.anchors.push({ x: center, y: round(Math.min(base, ...tops)) })
  })
  scale.ticks.forEach((tick, index) => {
    if (tick !== 0) layout.grid.push({ x1: left, x2: round(left + plotWidth), y1: round(y(tick)), y2: round(y(tick)) })
    layout.ticks.push({ x: left - 6, y: round(y(tick) + 4), text: tickTexts[index], anchor: 'end' })
  })
  layout.axis.push({ x1: left, x2: round(left + plotWidth), y1: round(base), y2: round(base) })
  if (extreme >= 0) {
    const value = series[0].values[extreme]
    const text = formatShort(value, lang)
    const labelY = value >= 0 ? y(value) - 6 : y(value) + 14
    if (textWidth(text) <= band * 1.6 && labelY <= top + PLOT_HEIGHT - 2) {
      layout.values.push({ x: round(left + (extreme + 0.5) * band), y: round(labelY), text, anchor: 'middle' })
    }
  }
  layout.order = categories.map((_, index) => index)
  return layout
}

function horizontalBarLayout(chart, width, lang, scale, tickTexts, extreme) {
  const { categories, series } = chart
  const count = series.length
  const barHeight = count === 1 ? 18 : count <= 3 ? 12 : 8
  const groupHeight = count * barHeight + GAP * (count - 1)
  const row = Math.max(28, groupHeight + 10)
  const left = Math.min(Math.round(width * 0.38), Math.ceil(Math.max(...categories.map(label => textWidth(label)))) + 14)
  const extremeValue = extreme >= 0 ? series[0].values[extreme] : null
  const extremeText = extremeValue === null ? '' : formatShort(extremeValue, lang)
  const lastTick = textWidth(tickTexts.at(-1))
  const right = Math.ceil(Math.max(12, lastTick / 2 + 4, extremeValue > 0 ? textWidth(extremeText) + 12 : 0))
  const plotWidth = width - left - right
  const top = 6
  const rows = categories.length * row
  const layout = { ...emptyLayout('bar', width, top + rows + 22), horizontal: true }
  const x = value => left + ((value - scale.min) / (scale.max - scale.min)) * plotWidth
  const base = x(0)
  categories.forEach((label, index) => {
    const rowTop = top + index * row
    const groupTop = rowTop + (row - groupHeight) / 2
    series.forEach((item, seriesIndex) => {
      const value = item.values[index]
      const d = value === null ? '' : barPath(groupTop + seriesIndex * (barHeight + GAP), barHeight, base, x(value))
      if (d) layout.marks.push({ d, series: seriesIndex, index })
    })
    layout.labels.push({ x: left - 8, y: round(rowTop + row / 2 + 4), text: fitText(label, left - 14), anchor: 'end' })
    layout.hits.push({ x: 0, y: rowTop, width, height: row, index })
    const ends = series.map(item => item.values[index]).filter(value => value !== null).map(x)
    layout.anchors.push({ x: round(ends.length ? Math.max(base, ...ends) : base), y: rowTop + 2 })
  })
  scale.ticks.forEach((tick, index) => {
    if (tick !== 0) layout.grid.push({ x1: round(x(tick)), x2: round(x(tick)), y1: top, y2: top + rows })
    layout.ticks.push({ x: round(x(tick)), y: top + rows + 15, text: tickTexts[index], anchor: 'middle' })
  })
  layout.axis.push({ x1: round(base), x2: round(base), y1: top, y2: top + rows })
  if (extremeValue !== null) {
    const tip = x(extremeValue)
    const labelX = extremeValue >= 0 ? tip + 6 : tip - 6
    const fits = extremeValue >= 0 || labelX - textWidth(extremeText) >= left
    if (fits) {
      layout.values.push({ x: round(labelX), y: round(top + extreme * row + row / 2 + 4), text: extremeText,
        anchor: extremeValue >= 0 ? 'start' : 'end' })
    }
  }
  layout.order = categories.map((_, index) => index)
  return layout
}

function lineLayout(chart, width, lang) {
  const { categories, series } = chart
  const values = series.flatMap(item => item.values).filter(value => value !== null)
  let low = Math.min(...values)
  let high = Math.max(...values)
  if (low >= 0 && low <= high / 2) low = 0
  if (high <= 0 && high >= low / 2) high = 0
  const scale = niceScale(low, high)
  const format = tickFormat(scale, lang)
  const tickTexts = scale.ticks.map(format)
  const count = categories.length
  const top = 12
  const y = value => top + ((scale.max - value) / (scale.max - scale.min)) * PLOT_HEIGHT

  // Values at the right end name each line's last point, unless they would collide.
  let ends = series.length > END_LABEL_MAX_SERIES ? [] : series
    .map((item, seriesIndex) => ({ seriesIndex, value: item.values[count - 1] }))
    .filter(end => end.value !== null)
    .map(end => ({ ...end, text: formatShort(end.value, lang), y: y(end.value) + 4 }))
  const sorted = [...ends].sort((a, b) => a.y - b.y)
  if (sorted.some((end, index) => index > 0 && end.y - sorted[index - 1].y < 13)) ends = []

  const left = Math.ceil(Math.max(...tickTexts.map(text => textWidth(text)))) + 10
  const right = Math.ceil(Math.max(12, ...ends.map(end => textWidth(end.text) + 14)))
  const plotWidth = width - left - right
  const step = count > 1 ? plotWidth / (count - 1) : 0
  const xAt = index => (count > 1 ? left + index * step : left + plotWidth / 2)
  const layout = emptyLayout('line', width, top + PLOT_HEIGHT + 24)
  layout.xs = categories.map((_, index) => round(xAt(index)))
  layout.plot = { top, bottom: top + PLOT_HEIGHT }
  layout.points = series.map(item => item.values.map((value, index) => (value === null ? null : { x: round(xAt(index)), y: round(y(value)) })))

  const areaBase = round(y(Math.max(scale.min, Math.min(0, scale.max))))
  const dotted = new Set()
  const addDot = (seriesIndex, index) => {
    const point = layout.points[seriesIndex][index]
    if (!point || dotted.has(`${seriesIndex}:${index}`)) return
    dotted.add(`${seriesIndex}:${index}`)
    layout.dots.push({ key: `${seriesIndex}:${index}`, cx: point.x, cy: point.y, series: seriesIndex, index })
  }
  layout.points.forEach((points, seriesIndex) => {
    let run = []
    const flush = () => {
      if (run.length > 1) {
        layout.lines.push({ series: seriesIndex, d: `M${run.map(point => `${point.x},${point.y}`).join('L')}` })
        if (series.length === 1) {
          layout.areas.push({ series: seriesIndex,
            d: `M${run[0].x},${areaBase}${run.map(point => `L${point.x},${point.y}`).join('')}L${run.at(-1).x},${areaBase}Z` })
        }
      } else if (run.length === 1) {
        addDot(seriesIndex, run[0].index)  // A point with no neighbours would otherwise be invisible.
      }
      run = []
    }
    points.forEach((point, index) => { if (point) run.push({ ...point, index }); else flush() })
    flush()
    if (count <= DOTS_MAX_POINTS) points.forEach((_, index) => addDot(seriesIndex, index))
    else addDot(seriesIndex, points.findLastIndex(point => point !== null))
  })
  for (const end of ends) {
    layout.values.push({ x: round(xAt(count - 1) + 8), y: round(end.y), text: end.text, anchor: 'start' })
  }

  // Category labels: every n-th one, counted back from the last so the latest is always labelled.
  const labelWidth = Math.max(...categories.map(label => textWidth(label))) + 16
  const stride = count > 1 ? Math.max(1, Math.ceil(labelWidth / step)) : 1
  for (let index = count - 1; index >= 0; index -= stride) {
    const text = fitText(categories[index], Math.max(labelWidth - 16, stride * step - 8))
    const half = textWidth(text) / 2
    const x = Math.min(Math.max(xAt(index), half + 1), width - half - 1)
    layout.labels.unshift({ x: round(x), y: top + PLOT_HEIGHT + 16, text, anchor: 'middle' })
  }
  scale.ticks.forEach((tick, index) => {
    if (tick !== 0) layout.grid.push({ x1: left, x2: round(left + plotWidth), y1: round(y(tick)), y2: round(y(tick)) })
    layout.ticks.push({ x: left - 6, y: round(y(tick) + 4), text: tickTexts[index], anchor: 'end' })
  })
  if (scale.min <= 0 && scale.max >= 0) layout.axis.push({ x1: left, x2: round(left + plotWidth), y1: round(y(0)), y2: round(y(0)) })
  categories.forEach((_, index) => {
    const from = count > 1 ? Math.max(left, xAt(index) - step / 2) : left
    const to = count > 1 ? Math.min(left + plotWidth, xAt(index) + step / 2) : left + plotWidth
    layout.hits.push({ x: round(from), y: top, width: round(Math.max(1, to - from)), height: PLOT_HEIGHT + 20, index })
    const tops = layout.points.map(points => points[index]).filter(Boolean).map(point => point.y)
    layout.anchors.push({ x: round(xAt(index)), y: tops.length ? Math.min(...tops) : top })
  })
  layout.order = categories.map((_, index) => index)
  return layout
}

// One whole split into at most six parts: a single 28 px bar, one block per part, shares printed where they fit.
function segmentedLayout(chart, width, lang) {
  const values = chart.series[0].values
  const total = sum(values)
  const parts = values.map((value, index) => ({ value, index })).filter(part => part.value > 0)
  const available = width - GAP * (parts.length - 1)
  const top = 4
  const layout = emptyLayout('segmented', width, SEGMENT_HEIGHT + top * 2)
  let x = 0
  for (const part of parts) {
    const blockWidth = (part.value / total) * available
    const share = partLabel(chart, part.value, total, lang)
    const fits = textWidth(share, INSIDE_FONT) + 16 <= blockWidth
    layout.blocks.push({ x: round(x), y: top, width: round(blockWidth), height: SEGMENT_HEIGHT, series: part.index, index: part.index,
      label: fits ? { x: round(x + 8), y: top + SEGMENT_HEIGHT / 2 + 4, text: share } : null })
    const hitWidth = Math.max(blockWidth + GAP, HIT_MIN)
    layout.hits.push({ x: round(x + blockWidth / 2 - hitWidth / 2), y: 0, width: round(hitWidth), height: SEGMENT_HEIGHT + top * 2, index: part.index })
    layout.anchors[part.index] = { x: round(x + blockWidth / 2), y: 0 }
    x += blockWidth + GAP
  }
  layout.order = parts.map(part => part.index)
  layout.legend = parts.map(part => ({ name: chart.categories[part.index], series: part.index }))
  layout.tooltipAbove = true
  layout.total = total
  return layout
}

// ---------------------------------------------------------------- legend, readout and table
export function legendItems(chart, layout) {
  if (layout.kind === 'segmented') return layout.legend
  if (layout.kind === 'stat' || chart.series.length < 2) return []
  return chart.series.map((item, index) => ({ name: item.name, series: index }))
}

// What the tooltip and the screen reader say for one category.
export function readout(chart, layout, index, lang = 'zh-CN') {
  const title = chart.categories[index] ?? ''
  if (chart.type === 'share') {
    const values = chart.series[0].values
    return { title, rows: [{ series: layout.kind === 'segmented' ? index : 0, value: withUnit(formatValue(values[index], lang), chart.unit),
      name: isPercent(chart.unit) ? '' : formatShare(values[index], sum(values), lang) }] }
  }
  return { title, rows: chart.series.map((item, seriesIndex) => ({ series: seriesIndex, name: item.name,
    value: withUnit(formatValue(item.values[index], lang), chart.unit) })) }
}

export function chartTable(chart, lang = 'zh-CN') {
  const en = lang === 'en-US'
  const unit = chart.unit ? (en ? ` (${chart.unit})` : `（${chart.unit}）`) : ''
  if (chart.type === 'share') {
    const values = chart.series[0].values
    const total = sum(values)
    const name = (chart.series[0].name || (en ? 'Value' : '数值')) + unit
    if (isPercent(chart.unit)) {
      return { head: [en ? 'Part' : '部分', name], rows: chart.categories.map((label, index) => [label, formatValue(values[index], lang)]),
        foot: [en ? 'Total' : '合计', formatValue(total, lang)] }
    }
    return {
      head: [en ? 'Part' : '部分', name, en ? 'Share' : '占比'],
      rows: chart.categories.map((label, index) => [label, formatValue(values[index], lang), formatShare(values[index], total, lang)]),
      foot: [en ? 'Total' : '合计', formatValue(total, lang), formatShare(1, 1, lang)],
    }
  }
  return {
    head: [en ? 'Category' : '类别', ...chart.series.map(item => item.name + unit)],
    rows: chart.categories.map((label, index) => [label, ...chart.series.map(item => formatValue(item.values[index], lang))]),
    foot: null,
  }
}

export function chartSubtitle(chart, lang = 'zh-CN') {
  const en = lang === 'en-US'
  if (chart.type === 'share') return `${en ? 'Total ' : '合计 '}${withUnit(formatValue(sum(chart.series[0].values), lang), chart.unit)}`
  return chart.unit ? `${en ? 'Unit: ' : '单位：'}${chart.unit}` : ''
}

export function chartDescription(chart, layout, lang = 'zh-CN') {
  const en = lang === 'en-US'
  const kinds = { bar: en ? 'bar chart' : '柱状图', line: en ? 'line chart' : '折线图', share: en ? 'share of a whole' : '占比图' }
  const kind = layout.horizontal && chart.type === 'bar' ? (en ? 'bar chart' : '条形图') : kinds[chart.type]
  return en
    ? `${chart.title}: ${kind}, ${chart.categories.length} categories, ${chart.series.length} series. Use the arrow keys to read the values, or switch to the table.`
    : `${chart.title}：${kind}，${chart.categories.length} 个类别，${chart.series.length} 个系列。可用方向键逐项查看数值，或切换到表格。`
}
