import test from 'node:test'
import assert from 'node:assert/strict'
import {
  CHART_URI_PREFIX, barPath, chartDescription, chartLayout, chartSubtitle, chartTable, columnPath, decodeChart, fitText,
  formatShare, formatShort, legendItems, niceScale, readout, textWidth, tickFormat, withUnit,
} from './chart.js'

const REVENUE = { version: 1, chart_type: 'bar', title: '营收', categories: ['2023', '2024', '2025'],
  series: [{ name: '营收', values: [8, 10, 12.5] }], unit: '亿元', caption: '来源：年报' }
const encode = spec => CHART_URI_PREFIX + Buffer.from(JSON.stringify(spec)).toString('base64')
const chart = changes => decodeChart(encode({ ...REVENUE, ...changes }))
// A column path's left and right edges.
const span = d => [Number(d.match(/^M([\d.]+),/)[1]), Number(d.match(/ ([\d.]+),[\d.]+V[\d.]+Z$/)[1])]

test('a chart artifact decodes to the chart, including CJK text', () => {
  assert.deepEqual(decodeChart(encode(REVENUE)), { type: 'bar', title: '营收', categories: ['2023', '2024', '2025'],
    series: [{ name: '营收', values: [8, 10, 12.5] }], unit: '亿元', caption: '来源：年报' })
})

test('a chart that cannot be drawn decodes to null', () => {
  for (const uri of [null, '/uploads/chart.png', `${CHART_URI_PREFIX}%%%`, `${CHART_URI_PREFIX}${Buffer.from('not json').toString('base64')}`]) {
    assert.equal(decodeChart(uri), null)
  }
  const broken = [
    { version: 2 }, { chart_type: 'pie' }, { categories: [] },
    { series: [{ name: 'x', values: [1, 2] }] },
    { series: [{ name: 'x', values: [null, null, null] }] },
    { series: Array.from({ length: 9 }, (_, index) => ({ name: String(index), values: [1, 2, 3] })) },
    { chart_type: 'share', series: [{ name: 'x', values: [1, -1, 2] }] },
    { chart_type: 'share', series: [{ name: 'x', values: [0, 0, 0] }] },
  ]
  for (const changes of broken) assert.equal(chart(changes), null, JSON.stringify(changes))
  assert.deepEqual(chart({ series: [{ name: 'x', values: [1, 'two', Infinity] }] }).series[0].values, [1, null, null])
})

test('axis ticks are round and cover the data', () => {
  assert.deepEqual(niceScale(0, 12.5), { min: 0, max: 15, step: 5, ticks: [0, 5, 10, 15] })
  assert.deepEqual(niceScale(-3, 7).ticks, [-4, -2, 0, 2, 4, 6, 8])
  assert.deepEqual(niceScale(5, 5).ticks, [0, 1, 2, 3, 4, 5])
  assert.deepEqual(niceScale(0, 0).ticks, [0, 0.2, 0.4, 0.6, 0.8, 1])
  assert.deepEqual(niceScale(0.1, 0.3).ticks, [0.1, 0.15, 0.2, 0.25, 0.3])
  const small = niceScale(0, 1)
  assert.equal(tickFormat(small)(0.4), '0.4')
  assert.equal(tickFormat(niceScale(0, 7000))(4000), '4,000')
  assert.equal(tickFormat(niceScale(0, 40000), 'en-US')(20000), '20K')
  assert.equal(tickFormat(niceScale(0, 40000), 'zh-CN')(20000), '2万')
})

test('numbers, units and labels', () => {
  assert.equal(withUnit('12', '%'), '12%')
  assert.equal(withUnit('12', '亿元'), '12亿元')
  assert.equal(withUnit('12', 'USD'), '12 USD')
  assert.equal(withUnit('-5', '$'), '-$5')
  assert.equal(withUnit('—', 'USD'), '—')
  assert.equal(formatShort(123456, 'en-US'), '123.46K')
  assert.equal(formatShort(1234.5, 'en-US'), '1,234.5')
  assert.equal(formatShare(1, 3, 'en-US'), '33.3%')
  assert.ok(Math.abs(textWidth('ab') - 13.2) < 1e-9)
  assert.equal(textWidth('营收'), 22)
  assert.equal(fitText('营收', 100), '营收')
  assert.equal(fitText('非常长的公司名称', 40), '非常长…')
})

test('bars are rounded at the data end and square at the baseline', () => {
  const up = columnPath(10, 20, 100, 40)
  assert.match(up, /^M10,100V44A4,4 0 0 1 14,40H26A4,4 0 0 1 30,44V100Z$/)
  const down = columnPath(10, 20, 100, 160)
  assert.match(down, /^M10,100V156A4,4 0 0 0 14,160H26A4,4 0 0 0 30,156V100Z$/)
  assert.equal(columnPath(10, 20, 100, 100.2), '')
  assert.equal(columnPath(10, 6, 100, 98).includes('A2,2'), true)  // The radius never exceeds the bar.
  assert.match(barPath(10, 18, 50, 150), /^M50,10H146A4,4 0 0 1 150,14V24A4,4 0 0 1 146,28H50Z$/)
  assert.match(barPath(10, 18, 50, 20), /^M50,10H24A4,4 0 0 0 20,14V24A4,4 0 0 0 24,28H50Z$/)
})

test('a few short categories make columns with the extreme labelled', () => {
  const layout = chartLayout(chart(), 480)
  assert.equal(layout.kind, 'bar')
  assert.equal(layout.horizontal, false)
  assert.equal(layout.marks.length, 3)
  assert.ok(layout.hits.every(hit => hit.width >= 24))
  assert.deepEqual(layout.values.map(value => value.text), ['12.5'])
  assert.deepEqual(layout.labels.map(label => label.text), ['2023', '2024', '2025'])
  assert.deepEqual(layout.ticks.map(tick => tick.text), ['0', '5', '10', '15'])
  assert.equal(layout.axis.length, 1)
  assert.equal(layout.grid.length, 3)  // The zero line is the axis, not a gridline.
  assert.deepEqual(legendItems(chart(), layout), [])  // One series needs no legend.
  for (const mark of layout.marks) {
    const [left, right] = span(mark.d)
    assert.equal(right - left, 24)
  }
})

test('two series make grouped columns 2 px apart with a legend', () => {
  const grouped = chart({ series: [{ name: 'A', values: [1, 2, 3] }, { name: 'B', values: [2, null, 4] }] })
  const layout = chartLayout(grouped, 480)
  assert.equal(layout.marks.length, 5)
  assert.deepEqual(layout.values, [])
  const [a, b] = layout.marks.filter(mark => mark.index === 0).map(mark => span(mark.d))
  assert.ok(Math.abs(b[0] - a[1] - 2) < 0.05, 'neighbouring bars are 2 px apart')
  assert.ok(a[1] - a[0] <= 24)
  assert.deepEqual(legendItems(grouped, layout), [{ name: 'A', series: 0 }, { name: 'B', series: 1 }])
  assert.deepEqual(readout(grouped, layout, 1, 'en-US'), { title: '2024', rows: [
    { series: 0, name: 'A', value: '2亿元' }, { series: 1, name: 'B', value: '—' }] })
})

test('many or long categories turn the bars horizontal', () => {
  const months = Array.from({ length: 13 }, (_, index) => `${index + 1}月`)
  const many = chartLayout(chart({ categories: months, series: [{ name: 'x', values: months.map((_, index) => index) }] }), 480)
  assert.equal(many.horizontal, true)
  assert.equal(many.hits.length, 13)
  assert.ok(many.height >= 13 * 28)
  const names = ['阿里巴巴集团控股有限公司', '腾讯控股有限公司', '百度在线网络技术有限公司']
  const long = chartLayout(chart({ categories: names }), 360)
  assert.equal(long.horizontal, true)
  assert.ok(long.labels.every(label => textWidth(label.text) <= 360 * 0.38))
  assert.equal(long.values[0].anchor, 'start')
  assert.equal(chartDescription(chart({ categories: names }), long), '营收：条形图，3 个类别，1 个系列。可用方向键逐项查看数值，或切换到表格。')
})

test('a line breaks at missing values and a single line gets an area wash', () => {
  const line = chart({ chart_type: 'line', categories: ['1月', '2月', '3月', '4月', '5月'],
    series: [{ name: '访问量', values: [3, 4, null, 6, 7] }] })
  const layout = chartLayout(line, 480)
  assert.equal(layout.kind, 'line')
  assert.equal(layout.lines.length, 2)
  assert.equal(layout.areas.length, 2)
  assert.equal(layout.dots.length, 4)  // Every point is marked on a short line.
  assert.deepEqual(layout.values.map(value => value.text), ['7'])  // The end value.
  assert.equal(layout.hits.length, 5)

  const two = chart({ chart_type: 'line', categories: ['a', 'b'], series: [{ name: 'A', values: [1, 10] }, { name: 'B', values: [2, 10.1] }] })
  const crowded = chartLayout(two, 480)
  assert.equal(crowded.areas.length, 0)
  assert.deepEqual(crowded.values, [])  // End labels that would collide are left to the legend and tooltip.
})

test('a long line labels every n-th category, always including the last', () => {
  const days = Array.from({ length: 90 }, (_, index) => `第${index + 1}天`)
  const layout = chartLayout(chart({ chart_type: 'line', categories: days, series: [{ name: 'x', values: days.map((_, index) => index % 7) }] }), 480)
  assert.equal(layout.labels.at(-1).text, '第90天')
  assert.ok(layout.labels.length < 20)
  for (let index = 1; index < layout.labels.length; index++) {
    const [previous, current] = [layout.labels[index - 1], layout.labels[index]]
    assert.ok(current.x - previous.x >= (textWidth(previous.text) + textWidth(current.text)) / 2, 'labels overlap')
  }
  assert.equal(layout.dots.length, 1)  // Only the end point is marked on a long line.
})

test('a share of up to six parts is one segmented bar with the shares inside', () => {
  const share = chart({ chart_type: 'share', title: '市场份额', categories: ['甲', '乙', '丙', '丁'],
    series: [{ name: '份额', values: [60, 30, 0, 10] }], unit: '%' })
  const layout = chartLayout(share, 400)
  assert.equal(layout.kind, 'segmented')
  assert.equal(layout.blocks.length, 3)  // A part at zero draws nothing.
  const covered = layout.blocks.reduce((total, block) => total + block.width, 0) + 2 * (layout.blocks.length - 1)
  assert.ok(Math.abs(covered - 400) < 0.1)
  assert.deepEqual(layout.blocks.map(block => block.label?.text ?? null), ['60%', '30%', '10%'])
  assert.deepEqual(layout.order, [0, 1, 3])
  assert.deepEqual(legendItems(share, layout).map(item => item.name), ['甲', '乙', '丁'])
  assert.ok(layout.hits.every(hit => hit.width >= 24))
  assert.equal(chartSubtitle(share), '合计 100%')
  assert.deepEqual(readout(share, layout, 1), { title: '乙', rows: [{ series: 1, value: '30%', name: '' }] })
  // Parts given in percent keep their values, even when they do not add up to 100.
  const rounded = chart({ chart_type: 'share', categories: ['a', 'b'], series: [{ name: '份额', values: [60.5, 38] }], unit: '%' })
  assert.deepEqual(chartLayout(rounded, 400).blocks.map(block => block.label.text), ['60.5%', '38%'])
  assert.deepEqual(chartTable(rounded), { head: ['部分', '份额（%）'], rows: [['a', '60.5'], ['b', '38']], foot: ['合计', '98.5'] })
  const narrow = chartLayout(chart({ chart_type: 'share', categories: ['a', 'b'], series: [{ name: 'x', values: [99, 1] }] }), 300)
  assert.equal(narrow.blocks[1].label, null)  // A share that does not fit stays in the tooltip and table.
})

test('a share of more than six parts becomes horizontal bars in one colour', () => {
  const parts = ['a', 'b', 'c', 'd', 'e', 'f', 'g']
  const share = chart({ chart_type: 'share', categories: parts, series: [{ name: 'x', values: [7, 6, 5, 4, 3, 2, 1] }] })
  const layout = chartLayout(share, 400)
  assert.equal(layout.horizontal, true)
  assert.ok(layout.marks.every(mark => mark.series === 0))
  assert.equal(readout(share, layout, 0).rows[0].series, 0)
})

test('a single value is a stat tile', () => {
  const layout = chartLayout(chart({ categories: ['2025'], series: [{ name: '营收', values: [12.5] }] }), 400)
  assert.deepEqual([layout.kind, layout.label, layout.note, layout.value], ['stat', '营收', '2025', '12.5亿元'])
})

test('the table view holds every value', () => {
  assert.deepEqual(chartTable(chart(), 'zh-CN'), { head: ['类别', '营收（亿元）'],
    rows: [['2023', '8'], ['2024', '10'], ['2025', '12.5']], foot: null })
  const share = chart({ chart_type: 'share', categories: ['a', 'b'], series: [{ name: 'Units', values: [1, 3] }], unit: '' })
  assert.deepEqual(chartTable(share, 'en-US'), { head: ['Part', 'Units', 'Share'],
    rows: [['a', '1', '25%'], ['b', '3', '75%']], foot: ['Total', '4', '100%'] })
  assert.equal(chartSubtitle(chart(), 'en-US'), 'Unit: 亿元')
})
