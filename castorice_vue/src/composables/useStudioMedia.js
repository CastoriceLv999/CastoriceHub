import { computed, inject, onBeforeUnmount, ref, watch } from 'vue'
import { mediaUrl, referenceProblem, requestStudio, studioFileType } from '../utils/studioMedia.js'

export function useStudioMedia(props, emit, video = false) {
  const language = inject('currentLang', ref('zh-CN'))
  const english = computed(() => language.value === 'en-US')
  const label = (zh, en) => english.value ? en : zh
  const draft = ref('')
  const refs = ref([])
  const results = ref([])
  const message = ref('')
  const uploading = ref(false)
  const generating = ref(false)
  const submitted = ref('')
  const busy = computed(() => generating.value || uploading.value)
  const controller = new AbortController()
  const signal = controller.signal
  watch(busy, value => emit('busy-change', value), { flush: 'sync' })
  onBeforeUnmount(() => controller.abort())

  function remove(index) {
    if (busy.value) return
    refs.value.splice(index, 1)
    message.value = ''
  }

  async function attach(files) {
    if (busy.value || props.externalDisabled || !props.active) return
    const pending = Array.from(files || [])
    const problem = referenceProblem([...refs.value, ...pending], video)
    const errors = {
      format: video ? label('请选择图片或视频文件。', 'Choose an image or video file.') : label('请选择图片文件。', 'Choose image files only.'),
      large: label('每份素材不能超过 100 MB。', 'Each file must be under 100 MB.'),
      videos: label('仅可选择一段源视频。', 'Use one source video at a time.'),
      edit: label('编辑视频时最多使用 4 张参考图。', 'Use up to four images with a source video.'),
      count: video ? label('最多使用 9 张参考图。', 'Use up to nine reference images.') : label('最多使用 3 张参考图。', 'Use up to three reference images.'),
    }
    if (problem) { message.value = errors[problem]; return }
    uploading.value = true
    message.value = ''
    try {
      for (const file of pending) {
        const body = new FormData()
        body.append('file', file)
        const data = await requestStudio('/api/upload', { method: 'POST', body, signal })
        if (!data.file_id || data.type !== studioFileType(file) || !mediaUrl(data.url)) throw new Error(errors.format)
        refs.value.push(data)
      }
    } catch (error) {
      if (!signal.aborted) message.value = label('上传失败 · ', 'Upload failed · ') + error.message
    } finally {
      uploading.value = false
    }
  }

  async function generate(text, body, record, resolveResults) {
    if (!text.trim() || busy.value || props.externalDisabled || !props.active) return
    generating.value = true
    message.value = ''
    submitted.value = text.trim()
    results.value = []
    try {
      const data = await requestStudio('/api/generate/' + (video ? 'video' : 'image'), {
        method: 'POST', signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...body, prompt: submitted.value, files: refs.value.map(r => r.file_id) })
      })
      const urls = await resolveResults(data, signal)
      if (signal.aborted) return
      results.value = Array.isArray(urls) ? urls.map(mediaUrl).filter(Boolean) : []
      if (!results.value.length) throw new Error(label('没有收到作品，请调整描述后重试。', 'No results. Try revising your prompt.'))
      emit('generation-complete', {
        ...record, prompt: submitted.value, results: results.value,
        refCount: refs.value.length, timestamp: Date.now()
      })
    } catch (error) {
      if (signal.aborted) return
      message.value = label('生成失败 · ', 'Generation failed · ') + error.message
      if (!draft.value) draft.value = submitted.value
    } finally {
      generating.value = false
    }
  }

  return { english, label, draft, refs, results, message, uploading, generating, submitted, busy, remove, attach, generate }
}
