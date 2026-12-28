<template>
  <StudioCanvas ref="canvas" :active="active" :external-disabled="externalDisabled" :session="session"
    :summary="formatStudioDetails({size, count}, session.english)" mode="image" @generate="generate" />
</template>

<script setup>
import { reactive, ref } from 'vue'
import StudioCanvas from './StudioCanvas.vue'
import { useStudioMedia } from '../composables/useStudioMedia.js'
import { formatStudioDetails, mediaUrl, studioFileType } from '../utils/studioMedia.js'

const props = defineProps({
  active: { type: Boolean, default: true },
  externalDisabled: Boolean,
  alpha: Number,
  size: String,
  count: Number,
  watermark: Boolean,
  promptExtend: { type: Boolean, default: true },
  negativePrompt: { type: String, default: '' }
})
const emit = defineEmits(['generation-complete', 'busy-change'])
const session = reactive(useStudioMedia(props, emit))
const canvas = ref()

function setPrompt(prompt, refFiles = []) {
  if (session.busy) return false
  session.draft = String(prompt || '')
  session.results = []
  session.message = ''
  const supplied = Array.isArray(refFiles) ? refFiles : []
  // Agent handoff reuses existing uploads. Never submit a paid job on navigation.
  session.refs = supplied
    .filter(file => file?.file_id && studioFileType(file) === 'image')
    .slice(0, 3)
    .map(file => ({ ...file, type: 'image', url: mediaUrl(file.url) }))
  if (supplied.length !== session.refs.length) {
    session.message = session.label('部分素材无法复用，请检查参考图。', 'Some references were omitted. Check your images.')
  }
  canvas.value?.focus()
  return true
}

function generate(text) {
  return session.generate(text, {
    size: props.size, n: props.count, watermark: props.watermark,
    prompt_extend: props.promptExtend, negative_prompt: props.negativePrompt
  }, { mode: 'image', size: props.size, count: props.count }, data => data.urls)
}
defineExpose({ setPrompt })
</script>
