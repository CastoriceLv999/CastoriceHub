import MarkdownIt from 'markdown-it'
import hljs from 'highlight.js/lib/common'
import { CITATION_MARK } from './citations.js'

const escape = text => String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')

export function highlightCode(code, language = '') {
  if (!language || !hljs.getLanguage(language)) return escape(code)
  try { return hljs.highlight(code, { language, ignoreIllegals: true }).value }
  catch { return escape(code) }
}

const markdown = new MarkdownIt({ html: false, breaks: true, linkify: true, highlight: highlightCode })
const originalLinkOpen = markdown.renderer.rules.link_open || ((tokens, index, options, env, renderer) => renderer.renderToken(tokens, index, options))
markdown.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
  tokens[index].attrSet('target', '_blank')
  tokens[index].attrSet('rel', 'noopener noreferrer')
  return originalLinkOpen(tokens, index, options, env, renderer)
}
// Images use the same URL validation as Markdown links. Keep unsupported protocols inert.
markdown.renderer.rules.image = (tokens, index) => {
  const token = tokens[index]
  const url = token.attrGet('src') || ''
  const alt = token.content || ''
  if (!/^https?:\/\//i.test(url)) return escape(alt)
  return `<a href="${escape(url)}" target="_blank" rel="noopener noreferrer"><img src="${escape(url)}" alt="${escape(alt)}" loading="lazy" referrerpolicy="no-referrer"></a>`
}
// Inline citations: with `citations` (utils/citations.js citationLabels()), an id such as [c3] becomes a
// numbered chip; a link to an id, [report.pdf](c3), keeps its text before the chip. A web source is a
// link; a document is a button whose data-citation the page handles. Ids that are not among the
// citations are dropped. Code spans and code blocks keep their text.
const CITATION = new RegExp(CITATION_MARK.source, 'y')
markdown.inline.ruler.before('link', 'citation', (state, silent) => {
  const labels = state.env?.citations
  if (!labels || state.src.charCodeAt(state.pos) !== 0x5B) return false
  CITATION.lastIndex = state.pos
  const match = CITATION.exec(state.src)
  if (!match || state.pos + match[0].length > state.posMax) return false
  if (!silent) {
    if (match[2]) state.push('text', '', 0).content = match[2]
    state.push('citation', '', 0).meta = { id: match[1] || match[3] }
  }
  state.pos += match[0].length
  return true
})
markdown.renderer.rules.citation = (tokens, index, options, env) => {
  const id = tokens[index].meta.id
  const label = env.citations.get(id)
  if (!label) return ''
  const title = escape(label.title)
  return label.href
    ? `<a class="citation-chip" href="${escape(label.href)}" target="_blank" rel="noopener noreferrer" title="${title}" aria-label="${label.number}: ${title}">${label.number}</a>`
    : `<button type="button" class="citation-chip" data-citation="${escape(id)}" title="${title}" aria-label="${label.number}: ${title}">${label.number}</button>`
}

export function renderMarkdown(text = '', { citations } = {}) {
  return markdown.render(String(text), citations?.size ? { citations } : {})
}
