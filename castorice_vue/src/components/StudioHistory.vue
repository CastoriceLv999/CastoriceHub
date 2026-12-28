<template>
  <button class="hub-square" type="button" :title="title" :aria-label="title" @click="dialog?.open()">
    <HubIcon name="history" :size="19" />
  </button>
  <StudioDialog ref="dialog" icon="history" :title="title">
    <template #tools>
      <button v-if="records.length" type="button" class="erase" @click="remove()">
        {{ label('清空记录', 'Clear all') }}
      </button>
    </template>
    <div class="past-work">
      <p v-if="message" role="status">{{ message }}</p>
      <div v-if="!records.length" class="no-history">
        <HubIcon name="clock" :size="32"/>
        <p>{{ label('暂无创作记录', 'No creations yet') }}</p>
        <span>{{ label('这里会保留最近 20 次创作的记录。', 'Your last 20 creations will appear here.') }}</span>
      </div>
      <article v-for="record in records" :key="record.id">
        <div class="record-head">
          <HubIcon :name="isVideo(record) ? 'video' : 'image'" :size="16" />
          <time>{{ formatTime(record.timestamp) }}</time>
          <span>{{ formatStudioDetails(record, english) }}</span>
          <span v-if="record.refCount">{{ label('参考素材 ', 'Refs ') + record.refCount }}</span>
          <button type="button" class="erase" :title="label('删除记录', 'Delete record')"
            :aria-label="label('删除记录', 'Delete record')" @click="remove(record)">
            <HubIcon name="trash" :size="16"/>
          </button>
        </div>
        <p>{{ record.prompt }}</p>
        <div class="thumbnails">
          <button v-for="(url,index) in record.results" :key="index + url" type="button"
            :aria-label="label('预览作品 ', 'Preview creation ') + (index + 1)" @click="open(url, record)">
            <HubIcon v-if="isVideo(record)" name="play" :size="22" />
            <HubIcon v-else-if="failed.includes(url)" name="image" :size="20"/>
            <img v-else :src="url" alt="" loading="lazy" decoding="async" @error="failed.push(url)" />
          </button>
        </div>
      </article>
    </div>
  </StudioDialog>
</template>

<script setup>
import { computed, inject, ref } from 'vue'
import HubIcon from './HubIcon.vue'
import StudioDialog from './StudioDialog.vue'
import { formatStudioDetails, mediaUrl } from '../utils/studioMedia.js'

const dialog = ref()
const confirm = inject('hubConfirm')
const preview = inject('imagePreview')
const language = inject('currentLang', ref('zh-CN'))
const english = computed(() => language.value === 'en-US')
const label = (zh, en) => english.value ? en : zh
const title = computed(() => label('创作记录', 'Creation history'))
const storageKey = 'castorice_studio_history'
const records = ref([])
const failed = ref([])
const message = ref('')
const isVideo = item => item.mode === 'video' || !!item.resolution
const open = (url, record) => preview?.value?.open(url, isVideo(record) ? 'video' : 'image')
const formatTime = ts => new Date(ts).toLocaleString(language.value, {dateStyle:'medium', timeStyle:'short'})

try {
  const parsed = JSON.parse(localStorage.getItem(storageKey) || '[]')
  if (Array.isArray(parsed)) {
    records.value = parsed.filter(item => item?.id && Array.isArray(item.results)).slice(0,20)
      .map(item => ({ ...item, results: item.results.map(mediaUrl).filter(Boolean) }))
  }
} catch {
  message.value = label('无法读取本机创作记录。', 'Could not read local history.')
}

function persist() {
  try {
    localStorage.setItem(storageKey, JSON.stringify(records.value))
    message.value = ''
  } catch {
    message.value = label('无法保存到本机，本次更改仅保留到页面关闭。', 'Changes will only last until the page closes.')
  }
}
function addRecord(record) {
  records.value.unshift({
    ...record, id: 'studio_' + Date.now() + '_' + Math.random().toString(36).slice(2, 6),
    results: record.results.map(mediaUrl).filter(Boolean)
  })
  records.value = records.value.slice(0, 20)
  persist()
}
async function remove(record) {
  // Keep any new result completed while the user is confirming.
  const targets = new Set(record ? [record.id] : records.value.map(item => item.id))
  const allowed = await confirm({
    title: record ? label('删除这条创作记录？', 'Delete this record?') : label('清空创作记录？', 'Clear creation history?'),
    body: label('仅删除此浏览器中的记录，已下载的文件会保留。', 'Only local history will be removed. Downloads are kept.'),
    ok: label('删除', 'Delete'), cancel: label('取消', 'Cancel'), danger: true
  })
  if (!allowed) return
  records.value = records.value.filter(item => !targets.has(item.id))
  persist()
}
defineExpose({ addRecord })
</script>

<style scoped>
.past-work { overflow:auto; padding:0 22px; overscroll-behavior:contain; scrollbar-width:thin; }
.no-history { min-height:min(310px,58vh); display:grid; justify-items:center; align-content:center; gap:10px; color:var(--hub-muted); text-align:center; }
.no-history p { color:var(--hub-text); font-size:17px; margin:0; }
.no-history span,.record-head,.erase { font-size:13px; color:var(--hub-muted); }
article { padding:16px 0 20px; }
article + article { border-top:1px solid var(--hub-edge); }
article p { font-size:15px; line-height:1.6; margin:6px 0 12px; white-space:pre-wrap; overflow-wrap:anywhere; }
.record-head,.thumbnails { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
.record-head > .hub-icon { color:var(--hub-accent); }
.erase,.thumbnails button {
  display:grid; place-items:center; margin:0; padding:0; border:0; background:none; cursor:pointer; color:var(--hub-muted);
  transition:background .2s, border-color .2s, color .2s;
}
.erase { margin-left:auto; padding:8px; border-radius:9px; }
.erase:hover { background:#f5879f1c; color:#ffbfd1; }
.thumbnails button { width:82px; height:64px; border-radius:11px; border:1px solid var(--hub-edge); background:var(--hub-hover); overflow:hidden; }
.thumbnails img { width:100%; height:100%; object-fit:cover; }
.thumbnails button:hover { border-color:var(--hub-accent); color:var(--hub-accent); }
</style>
