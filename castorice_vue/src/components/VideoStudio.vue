<template>
  <StudioCanvas :active="active" :external-disabled="externalDisabled" :session="session" :mode="mode"
    :summary="formatStudioDetails({mode:'video', resolution, duration, ratio}, session.english)"
    :status="status" :progress="progress" @generate="generate" />
</template>

<script setup>
import { reactive, computed, ref } from 'vue'
import StudioCanvas from './StudioCanvas.vue'
import { useStudioMedia } from '../composables/useStudioMedia.js'
import { formatStudioDetails, pollStudioVideo, studioMode } from '../utils/studioMedia.js'

const props = defineProps({
  active: { type: Boolean, default: true },
  externalDisabled: Boolean,
  resolution: String,
  ratio: String,
  duration: Number,
  watermark: Boolean,
  promptExtend: { type: Boolean, default: true },
  audio: { type: Boolean, default: true }
})
const emit = defineEmits(['generation-complete', 'busy-change'])
const session = reactive(useStudioMedia(props, emit, true))
const mode = computed(() => studioMode(session.refs))
const progress = ref(null)
const phase = ref('')
const status = computed(() => {
  const { label } = session
  return {
    PENDING: label('正在排队', 'Queued'),
    WAIT: label('等待资源', 'Waiting for resources'),
    PROCESS: label('正在处理素材', 'Processing references'),
    GENERATE: label('正在生成画面', 'Generating frames'),
    RENDER: label('正在渲染', 'Rendering')
  }[phase.value] || label('正在生成视频', 'Generating video')
})

function generate(text) {
  progress.value = null
  phase.value = ''
  const output = { resolution: props.resolution, ratio: props.ratio, duration: props.duration }
  return session.generate(text, {
    ...output, watermark: props.watermark, prompt_extend: props.promptExtend, audio: props.audio
  }, { ...output, mode: mode.value }, async (data, signal) => {
    if (!data.task_id) throw new Error(session.label('未收到任务编号。', 'Missing task ID.'))
    phase.value = data.status
    const urls = await pollStudioVideo(data.task_id, signal, (state, percent) => {
      phase.value = state
      progress.value = percent
    })
    if (urls === null) throw new Error(session.label('等待超时，任务编号 ', 'Timed out. Task ID ') + data.task_id)
    return urls
  })
}
</script>
