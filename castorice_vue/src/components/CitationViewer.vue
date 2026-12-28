<template>
  <Teleport to="body">
    <Transition name="citation" @after-leave="restoreFocus">
    <dialog v-if="citation" ref="overlay" class="citation-overlay" :aria-label="heading" @click.self="close" @cancel.prevent="close">
      <section ref="dialogRef" class="citation-dialog" tabindex="-1">
        <header class="citation-header">
          <div class="citation-heading">
            <strong>{{ citation.title || label('来源', 'Source') }}</strong>
            <span v-if="kind === 'pdf'">{{ pageLabel(page, lang) }}<template v-if="pageCount"> / {{ pageCount }}</template></span>
            <span v-else-if="citation.page">{{ pageLabel(citation.page, lang) }}</span>
          </div>
          <div class="citation-tools">
            <template v-if="kind === 'pdf'">
              <button type="button" :disabled="loading || page <= 1" :aria-label="label('上一页', 'Previous page')" @click="go(page - 1)"><HubIcon name="back" :size="16" /></button>
              <button type="button" :disabled="loading || !pageCount || page >= pageCount" :aria-label="label('下一页', 'Next page')" @click="go(page + 1)"><HubIcon name="chevron" :size="16" /></button>
              <button v-if="pageCount && page !== citedPage" type="button" :disabled="loading" @click="go(citedPage)">{{ label('回到引用页', 'Back to the cited page') }}</button>
            </template>
            <a v-if="openable" :href="citation.url" target="_blank" rel="noopener noreferrer">{{ label('打开文件', 'Open file') }}</a>
            <button type="button" class="citation-close" :aria-label="label('关闭', 'Close')" @click="close"><HubIcon name="x" :size="16" /></button>
          </div>
        </header>
        <p v-if="local" class="citation-path">{{ label('本机文件：', 'File on this computer: ') }}<code>{{ citation.quote }}</code></p>
        <blockquote v-else-if="citation.quote" class="citation-quote">{{ citation.quote }}</blockquote>
        <div v-if="kind === 'pdf'" ref="scrollRef" class="citation-page-scroll">
          <p v-if="error" class="citation-error" role="alert">{{ error }}</p>
          <div v-else class="citation-page" :style="{ width: `${size.width}px`, height: `${size.height}px` }">
            <canvas ref="canvasRef" :style="{ width: `${size.width}px`, height: `${size.height}px` }"></canvas>
            <mark v-for="(box, index) in boxes" :key="index" class="citation-mark"
                  :style="{ left: `${box.left}px`, top: `${box.top}px`, width: `${box.width}px`, height: `${box.height}px` }"></mark>
          </div>
          <p v-if="loading" class="citation-status" role="status">{{ label('正在打开 PDF…', 'Opening the PDF…') }}</p>
          <p v-else-if="notFound" class="citation-status" role="status">{{ label('未能在此页标出这段文字，引用的内容见上方。', 'Could not mark the passage on this page; the quoted text is above.') }}</p>
        </div>
        <p v-else-if="!local && !citation.quote" class="citation-status">{{ label('这个来源没有可显示的段落。', 'This source has no passage to show.') }}</p>
      </section>
    </dialog>
    </Transition>
  </Teleport>
</template>

<script setup>
import HubIcon from './HubIcon.vue'
// Opens a document citation: a PDF at the cited page, with the passage marked (pdf.js); other files
// show the passage and a link to the file. pdf.js loads the first time a PDF is opened.
import { computed, inject, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import { citationKind, citationTitle, isLocalFile, pageLabel, passageRanges, rangeBox } from '../utils/citations.js'

const props = defineProps({ citation: { type: Object, default: null } })
const emit = defineEmits(['close'])
const lang = inject('currentLang', ref('zh-CN'))
const label = (zh, en) => lang.value === 'en-US' ? en : zh

const overlay = ref(null)
const dialogRef = ref(null)
const scrollRef = ref(null)
const canvasRef = ref(null)
const page = ref(1)
const pageCount = ref(0)
const size = ref({ width: 0, height: 0 })
const boxes = ref([])
const loading = ref(false)
const notFound = ref(false)
const error = ref('')

const kind = computed(() => citationKind(props.citation))
const local = computed(() => isLocalFile(props.citation))
const citedPage = computed(() => Math.max(1, Math.min(props.citation?.page || 1, pageCount.value || Infinity)))
// A PDF opens here; other uploaded files (Word, Excel, text) open in the browser or download.
const openable = computed(() => kind.value !== 'pdf' && /^\/uploads\/[^/?#]+$/.test(props.citation?.url || ''))
const heading = computed(() => props.citation ? citationTitle(props.citation, lang.value) : '')

let pdfjsModule = null
let loadingTask = null
let pdfDocument = null
let renderTask = null
let generation = 0  // Work started for an earlier page or citation stops when this changes.
let returnFocus = null

async function pdfjs() {
  if (!pdfjsModule) {
    pdfjsModule = await import('pdfjs-dist')
    pdfjsModule.GlobalWorkerOptions.workerSrc = workerUrl
  }
  return pdfjsModule
}

function release() {
  renderTask?.cancel()
  renderTask = null
  loadingTask?.destroy()
  loadingTask = null
  pdfDocument = null
}

function failure(exc) {
  if (exc?.status === 404) return label('找不到这个文件，它可能已被删除。', 'The file is no longer there; it may have been deleted.')
  return label(`无法打开 PDF：${exc?.message || exc}`, `Could not open the PDF: ${exc?.message || exc}`)
}

async function openPdf(citation) {
  const current = ++generation
  Object.assign(size.value, { width: 0, height: 0 })
  pageCount.value = 0
  page.value = citation.page
  error.value = ''
  loading.value = true
  try {
    const library = await pdfjs()
    const response = await fetch(citation.url)
    if (!response.ok) throw Object.assign(new Error(`HTTP ${response.status}`), { status: response.status })
    const data = new Uint8Array(await response.arrayBuffer())
    if (current !== generation) return
    // CJK fonts that a PDF does not embed need Adobe's CMaps; vite.config.js serves them under /pdfjs.
    loadingTask = library.getDocument({ data, cMapUrl: '/pdfjs/cmaps/', cMapPacked: true, standardFontDataUrl: '/pdfjs/standard_fonts/' })
    const opened = await loadingTask.promise
    if (current !== generation) return
    pdfDocument = opened
    pageCount.value = opened.numPages
    page.value = citedPage.value
    await renderPage(current)
  } catch (exc) {
    if (current === generation) error.value = failure(exc)
  } finally {
    if (current === generation) loading.value = false
  }
}

async function renderPage(current) {
  const library = await pdfjs()
  const pdfPage = await pdfDocument.getPage(page.value)
  if (current !== generation) return
  const room = Math.max((scrollRef.value?.clientWidth || 860) - 32, 320)
  const viewport = pdfPage.getViewport({ scale: Math.min(room / pdfPage.getViewport({ scale: 1 }).width, 2.5) })
  boxes.value = []
  notFound.value = false
  size.value = { width: Math.floor(viewport.width), height: Math.floor(viewport.height) }
  await nextTick()
  const canvas = canvasRef.value
  if (!canvas || current !== generation) return
  const ratio = window.devicePixelRatio || 1
  canvas.width = Math.floor(viewport.width * ratio)
  canvas.height = Math.floor(viewport.height * ratio)
  renderTask?.cancel()
  renderTask = pdfPage.render({ canvas, viewport, transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0] })
  try {
    await renderTask.promise
  } catch (exc) {
    if (exc?.name === 'RenderingCancelledException') return
    throw exc
  }
  if (current !== generation || page.value !== citedPage.value || !props.citation?.quote) return
  const content = await pdfPage.getTextContent()
  if (current !== generation) return
  const items = content.items.filter(item => typeof item.str === 'string')
  const ranges = passageRanges(items.map(item => item.str), props.citation.quote)
  boxes.value = ranges.map(range => {
    const item = items[range.item]
    return rangeBox(range, item.str, library.Util.transform(viewport.transform, item.transform), item.width, viewport.scale)
  })
  notFound.value = !ranges.length
  await nextTick()
  scrollRef.value?.querySelector('.citation-mark')?.scrollIntoView({ block: 'center' })
}

async function go(number) {
  if (!pdfDocument || number < 1 || number > pageCount.value) return
  const current = ++generation
  page.value = number
  loading.value = true
  try {
    await renderPage(current)
  } catch (exc) {
    if (current === generation) error.value = failure(exc)
  } finally {
    if (current === generation) loading.value = false
  }
}

function restoreFocus() {
  if (props.citation) return
  returnFocus?.focus?.({ preventScroll:true })
  returnFocus = null
}

function close() {
  emit('close')
}

watch(() => props.citation, async (citation, previous) => {
  generation++
  release()
  boxes.value = []
  notFound.value = false
  if (!citation) return
  if (!previous) returnFocus = document.activeElement
  await nextTick()
  if (!overlay.value || props.citation !== citation) return
  if (!overlay.value.open) overlay.value.showModal()
  dialogRef.value?.focus({ preventScroll:true })
  if (kind.value === 'pdf') openPdf(citation)
})

onBeforeUnmount(() => {
  generation++
  release()
  overlay.value?.close()
})
</script>

<style scoped>
.citation-overlay { position:fixed; inset:0; width:100%; height:100%; max-width:none; max-height:none; border:none; margin:0; display:flex; align-items: center; justify-content: center; padding: 3vh 3vw; background:rgba(8,12,24,.32); backdrop-filter:blur(6px); }
.citation-dialog { display: flex; flex-direction: column; gap: 12px; width: min(960px, 100%); max-height: 100%; padding: 16px 18px; border:1px solid var(--hub-edge); border-radius:20px; background:var(--hub-raised); color:var(--hub-text); box-shadow: 0 20px 60px #0009; outline: none; }
.citation-header { flex: none; display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
.citation-heading { max-width:100%; display:flex; align-items: baseline; gap: 10px; min-width: 0; }
.citation-heading strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 52ch; }
.citation-heading span { color: #bfb5d8; font-size: 13px; white-space: nowrap; }
.citation-tools { display:flex; flex-wrap:wrap; align-items: center; gap: 8px; }
.citation-tools button, .citation-tools a { min-width: 32px; min-height: 32px; padding: 4px 10px; border: 1px solid #ffffff2a; border-radius: 8px; background: #ffffff0d; color: #e6dcff; font-size: 13px; text-decoration: none; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; }
.citation-tools button:disabled { opacity: .4; cursor: default; }
.citation-tools button:not(:disabled):hover, .citation-tools a:hover, .citation-tools :focus-visible { background: #ffffff1f; outline: 2px solid #b7a0f7; outline-offset: 1px; }
.citation-quote { flex: none; margin: 0; padding: 8px 14px; max-height: 8.5em; overflow: auto; border-left: 3px solid #f2c94c; background: #f2c94c12; color: #ece6d2; font-size: 14px; line-height: 1.6; white-space: pre-wrap; }
.citation-path { flex: none; margin: 0; font-size: 14px; color: #d6cfe9; overflow-wrap: anywhere; }
.citation-path code { background: #ffffff14; padding: 2px 6px; border-radius: 4px; }
.citation-page-scroll { position: relative; flex: 1; min-height: min(150px,28vh); overflow: auto; padding: 8px; border-radius: 10px; background: #0d0b16; }
.citation-page { position: relative; margin: 0 auto; background: #fff; box-shadow: 0 4px 18px #0008; }
.citation-page canvas { display: block; }
/* The marks sit on the canvas; multiply keeps the text under them readable. */
.citation-mark { position: absolute; background: #f2c94c; mix-blend-mode: multiply; opacity: .55; border-radius: 2px; pointer-events: none; }
.citation-status, .citation-error { margin: 10px 4px 0; font-size: 13px; color: #c9c0de; }
.citation-error { color: #ffbfba; }
@media (forced-colors: active) { .citation-mark { forced-color-adjust: none; background: Highlight; mix-blend-mode: normal; opacity: .4; } }
.citation-overlay::backdrop { background:transparent; }
.citation-enter-active,.citation-leave-active { transition:opacity .28s var(--hub-ease); }
.citation-enter-active .citation-dialog,.citation-leave-active .citation-dialog { transition:transform .28s var(--hub-ease); }
.citation-enter-from,.citation-leave-to { opacity:0; }
.citation-enter-from .citation-dialog,.citation-leave-to .citation-dialog { transform:translateY(12px) scale(.985); }
.citation-leave-active { pointer-events:none; }
</style>
