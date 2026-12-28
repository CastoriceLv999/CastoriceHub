<template>
  <figure class="chart-card">
    <figcaption class="chart-head">
      <span class="chart-heading">
        <strong class="chart-title">{{ chart.title }}</strong>
        <span v-if="subtitle" class="chart-subtitle">{{ subtitle }}</span>
      </span>
      <button v-if="layout.kind !== 'stat'" type="button" class="chart-toggle" :aria-pressed="showTable" @click="showTable = !showTable">
        {{ showTable ? label('图表', 'Chart') : label('表格', 'Table') }}
      </button>
    </figcaption>
    <ul v-if="!showTable && legend.length" class="chart-legend" :aria-label="label('图例', 'Legend')">
      <li v-for="item in legend" :key="item.series">
        <i :class="['legend-key', { 'is-line': chart.type === 'line' }]" :style="{ background: color(item.series) }" aria-hidden="true"></i>{{ item.name }}
      </li>
    </ul>
    <div v-show="!showTable" ref="plotRef" class="chart-plot">
      <div v-if="layout.kind === 'stat'" class="chart-stat">
        <span class="stat-label">{{ layout.label }}</span>
        <span class="stat-value">{{ layout.value }}</span>
        <span v-if="layout.note" class="stat-note">{{ layout.note }}</span>
      </div>
      <svg v-else class="chart-svg" :width="layout.width" :height="layout.height" :viewBox="`0 0 ${layout.width} ${layout.height}`"
        role="group" tabindex="0" :aria-label="description" @keydown="onKey" @focus="onFocus" @blur="onBlur"
        @pointerleave="onLeave" @pointerdown="keyboard = false">
        <line v-for="(line, i) in layout.grid" :key="`g${i}`" class="chart-grid" :x1="line.x1" :y1="line.y1" :x2="line.x2" :y2="line.y2" />
        <path v-for="(area, i) in layout.areas" :key="`r${i}`" class="chart-area" :d="area.d" :style="{ fill: color(area.series) }" />
        <path v-for="(mark, i) in layout.marks" :key="`m${i}`" :class="['chart-mark', { 'is-active': mark.index === active }]" :d="mark.d"
          :style="{ fill: color(mark.series) }" />
        <rect v-for="block in layout.blocks" :key="`b${block.index}`" :class="['chart-mark', { 'is-active': block.index === active }]"
          :x="block.x" :y="block.y" :width="block.width" :height="block.height" rx="4" :style="{ fill: color(block.series) }" />
        <template v-for="block in layout.blocks" :key="`s${block.index}`">
          <text v-if="block.label" class="chart-inside" :x="block.label.x" :y="block.label.y">{{ block.label.text }}</text>
        </template>
        <line v-for="(line, i) in layout.axis" :key="`a${i}`" class="chart-axis" :x1="line.x1" :y1="line.y1" :x2="line.x2" :y2="line.y2" />
        <line v-if="crosshair" class="chart-axis" :x1="crosshair.x" :y1="crosshair.top" :x2="crosshair.x" :y2="crosshair.bottom" />
        <path v-for="(line, i) in layout.lines" :key="`p${i}`" class="chart-line" :d="line.d" :style="{ stroke: color(line.series) }" />
        <circle v-for="dot in dots" :key="dot.key" class="chart-dot" :cx="dot.cx" :cy="dot.cy" r="5" :style="{ fill: color(dot.series) }" />
        <text v-for="(tick, i) in layout.ticks" :key="`t${i}`" class="chart-tick" :x="tick.x" :y="tick.y" :text-anchor="tick.anchor">{{ tick.text }}</text>
        <text v-for="(item, i) in layout.labels" :key="`l${i}`" class="chart-label" :x="item.x" :y="item.y" :text-anchor="item.anchor">{{ item.text }}</text>
        <text v-for="(item, i) in layout.values" :key="`v${i}`" class="chart-value" :x="item.x" :y="item.y" :text-anchor="item.anchor">{{ item.text }}</text>
        <rect v-for="hit in layout.hits" :key="`h${hit.index}`" class="chart-hit" :x="hit.x" :y="hit.y" :width="hit.width" :height="hit.height"
          @pointerenter="active = hit.index" @pointermove="active = hit.index" />
      </svg>
      <div v-if="tip" :class="['chart-tooltip', { 'is-below': tip.below }]" :style="{ left: `${tip.left}px`, top: `${tip.top}px` }" aria-hidden="true">
        <div class="tip-title">{{ tip.title }}</div>
        <div v-for="row in tip.rows" :key="row.series" class="tip-row">
          <i class="tip-key" :style="{ background: color(row.series) }"></i><strong>{{ row.value }}</strong><span v-if="row.name">{{ row.name }}</span>
        </div>
      </div>
    </div>
    <div v-if="showTable" class="chart-table-wrap" tabindex="0" :aria-label="`${chart.title} ${label('数据表', 'data table')}`">
      <table class="chart-table">
        <thead><tr><th v-for="(cell, i) in table.head" :key="i" scope="col">{{ cell }}</th></tr></thead>
        <tbody>
          <tr v-for="(row, r) in table.rows" :key="r"><th scope="row">{{ row[0] }}</th><td v-for="(cell, c) in row.slice(1)" :key="c">{{ cell }}</td></tr>
        </tbody>
        <tfoot v-if="table.foot">
          <tr><th scope="row">{{ table.foot[0] }}</th><td v-for="(cell, c) in table.foot.slice(1)" :key="c">{{ cell }}</td></tr>
        </tfoot>
      </table>
    </div>
    <p v-if="chart.caption" class="chart-caption">{{ chart.caption }}</p>
    <p class="chart-live" aria-live="polite">{{ liveText }}</p>
  </figure>
</template>

<script setup>
// A chart from the agent's create_chart tool. The geometry comes from utils/chart.js for the measured
// width; this component draws it and adds the hover and keyboard readout and the table view.
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { chartDescription, chartLayout, chartSubtitle, chartTable, legendItems, readout } from '../utils/chart.js'

const props = defineProps({ chart: { type: Object, required: true } })
const lang = inject('currentLang', ref('zh-CN'))
const label = (zh, en) => (lang.value === 'en-US' ? en : zh)
const color = series => `var(--series-${series + 1})`

const plotRef = ref(null)
const width = ref(560)
const showTable = ref(false)
const active = ref(null)
const keyboard = ref(false)

const layout = computed(() => chartLayout(props.chart, width.value, lang.value))
const legend = computed(() => legendItems(props.chart, layout.value))
// A single number already carries its unit.
const subtitle = computed(() => (layout.value.kind === 'stat' ? '' : chartSubtitle(props.chart, lang.value)))
const table = computed(() => chartTable(props.chart, lang.value))
const description = computed(() => chartDescription(props.chart, layout.value, lang.value))
const current = computed(() => (active.value === null ? null : readout(props.chart, layout.value, active.value, lang.value)))

const tip = computed(() => {
  const anchor = active.value === null ? null : layout.value.anchors[active.value]
  if (!current.value || !anchor) return null
  const edge = Math.min(110, layout.value.width / 2)
  return { ...current.value, left: Math.min(Math.max(anchor.x, edge), layout.value.width - edge), top: anchor.y,
    below: !layout.value.tooltipAbove && anchor.y < 64 }
})

// On a line chart the hovered position gets a vertical hairline and a dot on every line.
const crosshair = computed(() => {
  if (layout.value.kind !== 'line' || active.value === null) return null
  return { x: layout.value.xs[active.value], top: layout.value.plot.top, bottom: layout.value.plot.bottom }
})
const dots = computed(() => {
  const { kind, dots: marked, points } = layout.value
  if (kind !== 'line' || active.value === null) return marked
  const hovered = points.map((list, series) => list[active.value] && { key: `active${series}`, cx: list[active.value].x, cy: list[active.value].y, series })
  return [...marked.filter(dot => dot.index !== active.value), ...hovered.filter(Boolean)]
})

const liveText = computed(() => {
  const item = current.value
  if (!item) return ''
  const [colon, comma] = lang.value === 'en-US' ? [': ', ', '] : ['：', '，']
  const [row] = item.rows
  if (props.chart.type === 'share') return `${item.title}${colon}${row.value}${row.name ? `${comma}${label('占比', 'share')} ${row.name}` : ''}`
  return `${item.title}${colon}${item.rows.map(row => `${row.name} ${row.value}`.trim()).join(comma)}`
})

function onLeave() { if (!keyboard.value) active.value = null }
function onFocus(event) {
  keyboard.value = event.target.matches(':focus-visible')
  if (keyboard.value && active.value === null) active.value = layout.value.order[0] ?? null
}
function onBlur() { keyboard.value = false; active.value = null }
function onKey(event) {
  const order = layout.value.order
  const position = order.indexOf(active.value)
  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key]
  let next
  if (step) next = position < 0 ? 0 : Math.min(order.length - 1, Math.max(0, position + step))
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = order.length - 1
  else if (event.key === 'Escape') { active.value = null; return }
  else return
  event.preventDefault()
  keyboard.value = true
  active.value = order[next] ?? null
}

watch(() => props.chart, () => { active.value = null })
let observer
onMounted(() => {
  observer = new ResizeObserver(([entry]) => {
    const measured = Math.floor(entry.contentRect.width)
    if (measured > 0) width.value = measured  // 0 while the table is shown: keep the last width.
  })
  if (plotRef.value) observer.observe(plotRef.value)
})
onBeforeUnmount(() => observer?.disconnect())
</script>

<style scoped>
/* The chart palette for a dark surface (the app has no light theme). Series take slots 1-8 in order. */
.chart-card {
  --surface:var(--hub-surface); --text-primary:var(--hub-text); --text-secondary:var(--hub-muted); --grid:var(--hub-line); --axis:var(--hub-edge);
  --border:var(--hub-line);
  --series-1: #91bfff; --series-2: #ffa06f; --series-3: #6ce0ca; --series-4: #eabd60;
  --series-5: #e885bb; --series-6: #91d894; --series-7: #bfabff; --series-8: #ef8585;
  color-scheme: dark; position: relative; margin: 12px 0 0; padding: 14px 16px 12px; border: 1px solid var(--border);
  border-radius: 12px; background: var(--surface); color: var(--text-primary); font-size: 13px; line-height: 1.5;
}
.chart-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 8px; }
.chart-heading { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.chart-title { font-size: 14px; font-weight: 600; overflow-wrap: anywhere; }
.chart-subtitle { color: var(--text-secondary); font-size: 12px; }
.chart-toggle { flex-shrink: 0; background: transparent; border: 1px solid var(--border); color: var(--text-secondary); border-radius: 6px; padding: 3px 10px; font: inherit; font-size: 12px; cursor: pointer; }
.chart-toggle:hover, .chart-toggle:focus-visible { color: var(--text-primary); background: rgba(255, 255, 255, 0.06); }
.chart-toggle:focus-visible, .chart-table-wrap:focus-visible { outline: 2px solid #c7b0ff; outline-offset: 2px; }
.chart-legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 0 0 8px; padding: 0; list-style: none; color: var(--text-secondary); font-size: 12px; }
.chart-legend li { display: inline-flex; align-items: center; gap: 6px; }
.legend-key { width: 10px; height: 10px; border-radius: 2px; }
.legend-key.is-line { width: 14px; height: 2px; border-radius: 1px; }
.chart-plot { position: relative; }
.chart-svg { display: block; overflow: visible; }
.chart-svg:focus { outline: none; }
.chart-svg:focus-visible { outline: 2px solid #c7b0ff; outline-offset: 4px; border-radius: 4px; }
.chart-grid { stroke: var(--grid); stroke-width: 1; shape-rendering: crispEdges; }
.chart-axis { stroke: var(--axis); stroke-width: 1; shape-rendering: crispEdges; }
.chart-area { opacity: 0.1; }
.chart-line { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.chart-dot { stroke: var(--surface); stroke-width: 2; }
.chart-mark.is-active { filter: brightness(1.2); }
.chart-tick, .chart-label { fill: var(--text-secondary); font-size: 11px; }
.chart-tick { font-variant-numeric: tabular-nums; }
.chart-value { fill: var(--text-primary); font-size: 11px; font-weight: 500; }
.chart-inside { fill: #ffffff; font-size: 12px; font-weight: 500; pointer-events: none; }
.chart-hit { fill: transparent; }
.chart-tooltip { position: absolute; z-index: 2; transform: translate(-50%, calc(-100% - 10px)); max-width: 220px; padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; background:var(--hub-raised); box-shadow: 0 6px 20px rgba(0, 0, 0, 0.45); pointer-events: none; font-size: 12px; }
.chart-tooltip.is-below { transform: translate(-50%, 14px); }
.tip-title { color: var(--text-secondary); margin-bottom: 4px; overflow-wrap: anywhere; }
.tip-row { display: flex; align-items: center; gap: 6px; white-space: nowrap; }
.tip-row strong { color: var(--text-primary); font-weight: 600; font-variant-numeric: tabular-nums; }
.tip-row span { color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; }
.tip-key { flex-shrink: 0; width: 12px; height: 2px; border-radius: 1px; }
.chart-stat { display: flex; flex-direction: column; gap: 2px; padding: 4px 0; }
.stat-label, .stat-note { color: var(--text-secondary); font-size: 12px; }
.stat-value { font-size: 32px; font-weight: 600; line-height: 1.2; }
.chart-table-wrap { max-height: 320px; overflow: auto; }
.chart-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.chart-table th, .chart-table td { padding: 5px 8px; border-bottom: 1px solid var(--grid); text-align: right; white-space: nowrap; }
.chart-table th:first-child { text-align: left; white-space: normal; }
.chart-table thead th { position: sticky; top: 0; background: var(--surface); color: var(--text-secondary); font-weight: 500; }
.chart-table td { font-variant-numeric: tabular-nums; }
.chart-table tfoot th, .chart-table tfoot td { border-bottom: 0; font-weight: 600; }
.chart-caption { margin: 8px 0 0; color: var(--text-secondary); font-size: 12px; overflow-wrap: anywhere; }
.chart-live { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
</style>
