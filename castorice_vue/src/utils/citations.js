// Inline citations in Agent answers. The tools give each source an id (c1, c2, ...) and the model
// writes it in square brackets after the sentence that uses the source: "Revenue grew 12% [c1]".
// The page shows each id as a numbered chip, numbered like the source list under the answer.

const WEB_LINK = /^https?:\/\//i
const UPLOAD_LINK = /^\/uploads\/[^/?#]+$/

/** What opening a citation does: 'web' opens the page, 'pdf' the PDF at its page, 'document' shows the passage. */
export function citationKind(citation) {
  if (citation?.sourceType === 'web' && WEB_LINK.test(citation.url || '')) return 'web'
  if (citation?.sourceType === 'document' && citation.page && UPLOAD_LINK.test(citation.url || '') &&
      /\.pdf$/i.test(citation.title || citation.url)) return 'pdf'
  return 'document'
}

/** A file read from this computer (read_file) has no upload address; its "quote" is its path. */
export function isLocalFile(citation) {
  return citation?.sourceType === 'document' && !citation.url && !citation.fileId
}

export function pageLabel(page, lang = 'zh-CN') {
  return lang === 'en-US' ? `p. ${page}` : `第 ${page} 页`
}

/** The chip's tooltip and accessible name: the source's title and, for a document, its page. */
export function citationTitle(citation, lang = 'zh-CN') {
  const title = citation.title || citation.url || (lang === 'en-US' ? 'Source' : '来源')
  return citation.page ? `${title} · ${pageLabel(citation.page, lang)}` : title
}

/** id -> { number, title, href } for the Markdown renderer; `href` only for web pages. */
export function citationLabels(citations = [], lang = 'zh-CN') {
  return new Map(citations.map((citation, index) => [citation.id, {
    number: index + 1,
    title: citationTitle(citation, lang),
    href: citationKind(citation) === 'web' ? citation.url : null,
  }]))
}

/**
 * A citation id in an answer, such as [c3]. Small models also write [ c3 ] or a link, [report.pdf](c3).
 * Groups: 1 the id; or 2 the link text and 3 the id. The backend reads the same forms (agent/engine.py).
 */
export const CITATION_MARK = /\[[ \t]*(c\d{1,4})[ \t]*\]|\[([^[\]\n]{0,200})\]\([ \t]*(c\d{1,4})[ \t]*\)/g

/** The answer as text, for copying: ids become the numbers the page shows ([c3] -> [2]); unknown ids go. */
export function numberCitations(text, citations = []) {
  if (!citations?.length) return text
  const numbers = new Map(citations.map((citation, index) => [citation.id, index + 1]))
  return String(text).replace(CITATION_MARK, (mark, id, label, linked) => {
    const number = numbers.get(id || linked)
    return (label ?? '') + (number ? `[${number}]` : '')
  })
}

// ---------------------------------------------------------------- finding the passage on a PDF page
// The backend took the passage from the PDF with pdfplumber; pdf.js splits the same page into other
// pieces, with other spaces and line breaks. Both sides are compared without white space, in
// compatibility form (NFKC: ligatures and full-width forms), and in lower case.

const fold = character => character.normalize('NFKC').toLowerCase().replace(/\s+/g, '')

/**
 * Where `quote` is on a page whose text pdf.js gave as `items` (strings, in order): a list of
 * { item, start, end } character ranges, empty when it is not there. The backend shortens long
 * quotes with "…"; when the whole quote is not found (text extraction differs), a shorter start is.
 */
export function passageRanges(items, quote) {
  const target = Array.from(String(quote ?? '').replace(/…$/, ''), fold).join('')
  if (target.length < 2) return []
  let text = ''
  const places = []  // For each character of `text`: [item, offset].
  items.forEach((item, index) => {
    const value = String(item ?? '')
    for (let offset = 0; offset < value.length; offset++) {
      for (const character of fold(value[offset])) {
        text += character
        places.push([index, offset])
      }
    }
  })
  for (const length of [target.length, 120, 60, 30, 12]) {
    if (length > target.length) continue
    const start = text.indexOf(target.slice(0, length))
    if (start >= 0) return rangesOf(places.slice(start, start + length))
  }
  return []
}

function rangesOf(places) {
  const ranges = []
  for (const [item, offset] of places) {
    const last = ranges.at(-1)
    if (last?.item === item) last.end = Math.max(last.end, offset + 1)
    else ranges.push({ item, start: offset, end: offset + 1 })
  }
  return ranges
}

/**
 * The box of a highlighted range on the page, in CSS pixels of `viewport`. `device` is the text
 * item's transform on the viewport (pdf.js Util.transform(viewport.transform, item.transform)) and
 * `width` the item's width at scale 1. Characters are taken as equally wide, which is close enough
 * to mark a passage.
 */
export function rangeBox(range, text, device, width, scale) {
  const [, , c, d, e, f] = device
  const size = Math.hypot(c, d)
  const length = Math.max(String(text).length, 1)
  const full = width * scale
  return { left: e + full * range.start / length, top: f - size * 0.9, width: full * (range.end - range.start) / length, height: size * 1.2 }
}
