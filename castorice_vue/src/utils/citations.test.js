import test from 'node:test'
import assert from 'node:assert/strict'
import { citationKind, citationLabels, citationTitle, isLocalFile, numberCitations, passageRanges, rangeBox } from './citations.js'

const web = { id: 'c1', sourceType: 'web', title: 'News', url: 'https://news.example/a' }
const pdf = { id: 'c2', sourceType: 'document', title: 'report.pdf', url: '/uploads/f1.pdf', fileId: 'f1', page: 4, quote: 'Revenue grew' }

test('a citation opens a web page, a PDF page or the passage', () => {
  assert.equal(citationKind(web), 'web')
  assert.equal(citationKind(pdf), 'pdf')
  assert.equal(citationKind({ ...pdf, page: null }), 'document')  // Word, Excel and text files have no pages.
  assert.equal(citationKind({ ...pdf, title: 'notes.docx', url: '/uploads/f1.docx' }), 'document')
  assert.equal(citationKind({ ...pdf, url: 'https://evil.example/f1.pdf' }), 'document')  // Only uploads open in the viewer.
  assert.equal(citationKind({ ...pdf, url: '/uploads/../settings.json' }), 'document')
  assert.equal(citationKind({ ...web, url: 'javascript:alert(1)' }), 'document')
  const local = { id: 'c3', sourceType: 'document', title: 'minutes.txt', quote: 'D:\\notes\\minutes.txt' }
  assert.ok(isLocalFile(local))
  assert.ok(!isLocalFile(pdf))
})

test('chips are numbered like the source list and named by title and page', () => {
  const labels = citationLabels([web, pdf], 'en-US')
  assert.deepEqual(labels.get('c1'), { number: 1, title: 'News', href: 'https://news.example/a' })
  assert.deepEqual(labels.get('c2'), { number: 2, title: 'report.pdf · p. 4', href: null })
  assert.equal(citationTitle(pdf), 'report.pdf · 第 4 页')
  assert.equal(citationTitle({ id: 'c4', sourceType: 'web', url: 'https://a.example' }), 'https://a.example')
})

test('copied answers carry the numbers the page shows', () => {
  assert.equal(numberCitations('Revenue grew [c2], news agrees [c1][c7].', [web, pdf]), 'Revenue grew [2], news agrees [1].')
  assert.equal(numberCitations('Minutes [ c2 ], from [minutes.md](c1) and [old](c7).', [web, pdf]), 'Minutes [2], from minutes.md[1] and old.')
  assert.equal(numberCitations('Chat text [c1]', []), 'Chat text [c1]')
  assert.equal(numberCitations('Chat text [c1]', undefined), 'Chat text [c1]')
})

test('the passage is found on the page despite other spaces and line breaks', () => {
  // pdf.js splits the page into pieces; the backend's copy of the passage has other white space.
  const items = ['第三季度营收增长 ', '12%，', '成本下降。', ' Revenue  grew', ' by 12 percent.']
  assert.deepEqual(passageRanges(items, '营收增长12%， 成本下降'), [
    { item: 0, start: 4, end: 8 }, { item: 1, start: 0, end: 4 }, { item: 2, start: 0, end: 4 }])
  assert.deepEqual(passageRanges(items, 'revenue grew by 12'), [{ item: 3, start: 1, end: 14 }, { item: 4, start: 1, end: 6 }])
  // Ligatures and full-width forms compare equal (NFKC).
  assert.deepEqual(passageRanges(['The ﬁnal ﬁgure'], 'final figure'), [{ item: 0, start: 4, end: 14 }])
  assert.deepEqual(passageRanges(['ＡＢＣ 123'], 'abc123'), [{ item: 0, start: 0, end: 7 }])
})

test('a shortened or partly different passage is found by its start', () => {
  const items = ['Shipments reached 12 GWh in 2025, ', 'up from 7 GWh.']
  // The backend shortens long quotes with "…".
  assert.deepEqual(passageRanges(items, 'Shipments reached 12 GWh…'), [{ item: 0, start: 0, end: 24 }])
  // The end differs (another extraction): the first 12 characters still mark the place.
  assert.deepEqual(passageRanges(items, 'Shipments reached twelve gigawatt hours in 2025'), [{ item: 0, start: 0, end: 13 }])
  assert.deepEqual(passageRanges(items, 'Something else entirely'), [])
  assert.deepEqual(passageRanges(items, ''), [])
  assert.deepEqual(passageRanges([], 'Shipments'), [])
})

test('a range becomes a box on the rendered page', () => {
  // A 10 pt line at (72, 700) on a 792 pt page, at scale 2: the viewport flips y.
  const box = rangeBox({ start: 2, end: 6 }, 'abcdefgh', [20, 0, 0, -20, 144, 184], 80, 2)
  assert.deepEqual(box, { left: 144 + 160 * 2 / 8, top: 184 - 18, width: 160 * 4 / 8, height: 24 })
})
