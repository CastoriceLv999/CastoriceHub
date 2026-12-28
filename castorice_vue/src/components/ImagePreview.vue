<template>
  <StudioDialog ref="dialog" :icon="kind" :title="title" large @closing="pause" @closed="src=''">
    <template #tools>
      <a class="save-media" :href="src" target="_blank" download rel="noopener noreferrer"
        :title="label('下载', 'Download')" :aria-label="label('下载', 'Download')">
        <HubIcon name="download" :size="17" />
      </a>
    </template>
    <div class="preview-stage">
      <p v-if="error" role="status">{{ label('暂时无法预览，文件可能已经过期。', 'Preview unavailable. This file may have expired.') }}</p>
      <video v-else-if="kind==='video'" ref="player" :src="src" controls playsinline preload="metadata" @error="error=true" />
      <img v-else :src="src" :alt="title" decoding="async" @error="error=true" />
    </div>
  </StudioDialog>
</template>

<script setup>
import { computed, inject, ref } from 'vue'
import StudioDialog from './StudioDialog.vue'
import HubIcon from './HubIcon.vue'
import { mediaUrl } from '../utils/studioMedia.js'

const language = inject('currentLang', ref('zh-CN'))
const label = (zh, en) => language.value === 'en-US' ? en : zh
const dialog = ref()
const player = ref()
const error = ref(false)
const src = ref('')
const kind = ref('image')
const title = computed(() => kind.value === 'video' ? label('视频预览', 'Video preview') : label('图片预览', 'Image preview'))

function pause() { player.value?.pause() }
function open(source, type) {
  pause()
  src.value = mediaUrl(source)
  kind.value = type === 'video' || /\.(mp4|avi|mkv|mov|webm)(?:[?#]|$)/i.test(src.value) ? 'video' : 'image'
  error.value = !src.value
  dialog.value?.open()
}
function close() { dialog.value?.close() }
defineExpose({ open, show: open, close })
</script>

<style scoped>
.preview-stage { display:grid; min-height:0; place-items:center; padding:12px; }
.preview-stage img,.preview-stage video { display:block; max-width:calc(94vw - 30px); max-height:calc(90dvh - 94px); border-radius:12px; object-fit:contain; }
.preview-stage video { width:min(960px,87vw); background:#07091a; }
.preview-stage p { text-align:center; color:var(--hub-muted); padding:28px 16px; }
.save-media { display:grid; place-items:center; color:var(--hub-muted); width:32px; height:32px; border-radius:10px; transition:color .2s, background .2s; }
.save-media:hover { color:var(--hub-text); background:var(--hub-hover); }
</style>
