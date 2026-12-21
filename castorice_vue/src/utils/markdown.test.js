import test from 'node:test'
import assert from 'node:assert/strict'
import { renderMarkdown, highlightCode } from './markdown.js'

test('code keeps empty collections, calls and operators', () => {
  const html = renderMarkdown('```python\nx = []\nf()\ny = {}\nz = 2 ** 3\n```')
  assert.ok(html.replace(/<[^>]*>/g, '').includes('x = []\nf()\ny = {}\nz = 2 ** 3'))
  assert.ok(!html.includes('<strong>'))
})

test('headings, tables, lists and blockquotes render as semantic elements', () => {
  const html = renderMarkdown('# Heading\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n- Item\n\n> Quote')
  for (const tag of ['h1', 'table', 'ul', 'blockquote']) assert.ok(html.includes(`<${tag}`))
})

test('unsafe links are inert and external links have safe attributes', () => {
  assert.ok(!renderMarkdown('[run](javascript:alert(1))').includes('href="javascript:'))
  const html = renderMarkdown('[source](https://example.com)')
  assert.ok(html.includes('rel="noopener noreferrer"'))
  assert.ok(html.includes('target="_blank"'))
})

test('highlighting escapes HTML, highlights known languages and handles unknown ones', () => {
  assert.ok(highlightCode('const n = 2;', 'javascript').includes('hljs-keyword'))
  assert.ok(!highlightCode('<script>alert(1)</script>', 'unknown').includes('<script>'))
  assert.equal(highlightCode('x = []', 'unknown'), 'x = []')
})
test('source HTML is escaped', () => {
  assert.ok(!renderMarkdown('<img src=x onerror=alert(1)>').includes('<img'))
})

test('citation ids become numbered chips outside code', async () => {
  const { citationLabels } = await import('./citations.js')
  const citations = citationLabels([
    { id: 'c2', sourceType: 'web', title: 'News "today"', url: 'https://news.example/a' },
    { id: 'c1', sourceType: 'document', title: 'report.pdf', url: '/uploads/abc.pdf', page: 4, quote: 'Revenue' },
  ])
  const html = renderMarkdown('Revenue grew [c1], news agrees [c2][c9]. `[c1]`\n\n```\n[c2]\n```', { citations })
  assert.ok(html.includes('<button type="button" class="citation-chip" data-citation="c1" title="report.pdf · 第 4 页" aria-label="2: report.pdf · 第 4 页">2</button>'))
  assert.ok(html.includes('<a class="citation-chip" href="https://news.example/a" target="_blank" rel="noopener noreferrer" title="News &quot;today&quot;" aria-label="1: News &quot;today&quot;">1</a>'))
  assert.ok(!html.includes('[c9]'))  // An id without a source is dropped.
  assert.ok(html.includes('<code>[c1]</code>'))
  assert.ok(html.includes('[c2]\n</code></pre>'))
  // Without citations, the text stays as written.
  assert.ok(renderMarkdown('See [c1].').includes('See [c1].'))
  // Small models also write an id with spaces, or as a link whose text stays.
  const loose = renderMarkdown('Minutes[ c1 ]. Source: [minutes.md](c1), [site](c2).', { citations })
  assert.equal(loose.match(/data-citation="c1"/g)?.length, 2)
  assert.ok(loose.includes('Source: minutes.md<button'))
  assert.ok(loose.includes('site<a class="citation-chip" href="https://news.example/a"'))
  assert.ok(!loose.includes('href="c1"') && !loose.includes('href="c2"') && !loose.includes('[ c1 ]'))
})
