<template>
  <div class="custom-background" :class="{ reduced: appearance.reduce_motion }" :style="surfaceStyle">
    <video v-if="media.mode === 'video'" :key="'v:' + media.url" ref="videoRef" :src="media.url"
      class="wallpaper" :class="{ visible }" :style="mediaStyle" aria-hidden="true"
      muted loop playsinline disablepictureinpicture preload="auto"
      @loadeddata="available" @playing="playing" @pause="pausedEvent" @error="failed" />
    <img v-else-if="media.mode === 'image'" :key="'i:' + media.url" ref="imageRef" :src="media.url"
      class="wallpaper" :class="{ visible }" :style="mediaStyle" alt="" decoding="async"
      @load="available" @error="failed" />
    <div class="background-shade" :style="{ opacity: appearance.background_dim }" />
    <p v-if="error" class="background-error" role="status">{{ error }}</p>
  </div>
</template>

<script setup>
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { defaultAppearance } from '../composables/useApplicationSettings.js'
import { backgroundMediaStyle, backgroundSource, shouldPlayBackground } from '../utils/backgroundPlayback.js'

const props = defineProps({ paused: Boolean })
const emit = defineEmits(['ready', 'playing-change', 'mode-change'])
const appearance = inject('appAppearance', ref(defaultAppearance))
const videoRef = ref(null)
const imageRef = ref(null)
const error = ref('')
const visible = ref(false)
const unreadable = ref(false)
const media = computed(() => backgroundSource(appearance.value, __HUB_HAS_BACKGROUND__))
const mediaStyle = computed(() => backgroundMediaStyle(appearance.value))
const surfaceStyle = computed(() => {
  const a = appearance.value
  return { background: a.background_mode === 'gradient' || (a.background_mode === 'default' && (!__HUB_HAS_BACKGROUND__ || unreadable.value))
    ? `radial-gradient(ellipse at 74% 16%, #424577 0%, transparent 60%), linear-gradient(135deg,${a.background_color},#0c1021)`
    : a.background_color }
})

const motion = typeof window !== 'undefined' ? window.matchMedia?.('(prefers-reduced-motion: reduce)') : null
let disposed = false
let manualPlay = false
let playAttempt = 0
let pendingPlay = null
let noticeTimer
let isPlaying = false
function setPlaying(value) {
  if (isPlaying !== value) {
    isPlaying = value
    emit('playing-change', value)
  }
}

function resume(manual = false) {
  const video = videoRef.value
  if (!video || disposed || unreadable.value) return
  if (manual === true) manualPlay = true
  const settings = appearance.value
  const canPlay = shouldPlayBackground({
    paused: props.paused, hidden: document.hidden, pauseHidden: settings.pause_hidden,
    reduced: settings.reduce_motion || motion?.matches, manual: manualPlay
  })
  if (!canPlay) {
    playAttempt++
    pendingPlay = null
    video.pause()
    setPlaying(false)
    return
  }
  if (!video.paused || pendingPlay) return
  const attempt = ++playAttempt
  video.muted = true
  const promise = video.play()
  if (promise) {
    pendingPlay = promise
    promise.catch(() => {
      // The browser may require a gesture. Keep the first frame and let
      // the regular toolbar control retry without replacing the source.
      if (!disposed && attempt === playAttempt && videoRef.value === video) setPlaying(false)
    }).finally(() => {
      if (attempt === playAttempt) pendingPlay = null
    })
  }
}

function activeTarget(target) {
  return !disposed && target && (target === videoRef.value || target === imageRef.value)
}

function available(event) {
  if (!activeTarget(event.target)) return
  visible.value = true
  emit('ready', true)
  resume()
}

function playing(event) {
  if (!activeTarget(event.target)) return
  available(event)
  if (!event.target.paused) setPlaying(true)
}

function pausedEvent(event) {
  if (activeTarget(event.target) && event.target.paused) setPlaying(false)
}

function failed(event) {
  if (!activeTarget(event.target)) return
  visible.value = false
  unreadable.value = true
  setPlaying(false)
  emit('mode-change', 'none')
  emit('ready', true)
  error.value = '背景暂时无法读取，可在背景与外观中更换。'
  clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => { error.value = '' }, 5200)
}

function sync() { resume() }
function resetMotion() { manualPlay = false; resume() }

watch([() => media.value.mode, () => media.value.url], ([mode]) => {
  clearTimeout(noticeTimer)
  error.value = ''
  unreadable.value = false
  visible.value = false
  manualPlay = false
  playAttempt++
  pendingPlay = null
  videoRef.value?.pause()
  setPlaying(false)
  emit('mode-change', mode)
  emit('ready', mode === 'none')
}, { immediate: true })
watch([() => props.paused, () => appearance.value.pause_hidden], sync, { flush: 'post' })
watch(() => appearance.value.reduce_motion, resetMotion, { flush: 'post' })
onMounted(() => {
  document.addEventListener('visibilitychange', sync)
  motion?.addEventListener?.('change', resetMotion)
  resume()
})
onBeforeUnmount(() => {
  disposed = true
  playAttempt++
  clearTimeout(noticeTimer)
  document.removeEventListener('visibilitychange', sync)
  motion?.removeEventListener?.('change', resetMotion)
  const video = videoRef.value
  if (video) {
    video.pause()
    video.removeAttribute('src')
    video.load()
  }
})
defineExpose({ videoRef, resume })
</script>

<style scoped>
.custom-background { position: absolute; inset: 0; overflow: hidden; pointer-events: none; }
.wallpaper {
  position: absolute; display: block; opacity: 0;
  inset: calc(-1 * var(--overscan));
  width: calc(100% + 2 * var(--overscan));
  height: calc(100% + 2 * var(--overscan));
  transition: opacity 420ms cubic-bezier(.22,.72,.24,1);
}
.wallpaper.visible { opacity: 1; }
.background-shade { position: absolute; inset: 0; background: black; transition: opacity 200ms ease; }
.background-error {
  position: absolute; bottom: 12px; left: 16px; max-width: 70vw;
  padding: 6px 12px; color: #ffdfc8; background: #171b31b3;
  border: 1px solid #d8dcff40; border-radius: 12px; font-size: 13px;
}
.reduced .wallpaper, .reduced .background-shade { transition: none; }
@media (prefers-reduced-motion: reduce) { .wallpaper, .background-shade { transition: none; } }
</style>
