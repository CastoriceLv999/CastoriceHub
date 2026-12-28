<template>
  <div class="history-controls">
    <button type="button" :title="newLabel" :aria-label="newLabel" :disabled="inert" @click="startNewSession">
      <HubIcon name="plus" />
    </button>
    <button ref="trigger" type="button" :title="heading" :aria-label="heading" aria-haspopup="dialog"
      :aria-expanded="visible" :disabled="inert" @click="show">
      <HubIcon name="history" />
    </button>
    <Teleport to="body">
      <dialog ref="dialog" class="history-drawer" :class="{ visible }" :aria-label="heading"
        @cancel.prevent="cancel" @click.self="close" @close="onClose" @transitionend.self="finish">
        <section class="history-panel" :inert="!visible">
          <header>
            <HubIcon name="history" :size="20" />
            <h2>{{ heading }}</h2>
            <button type="button" :title="closeLabel" :aria-label="closeLabel" @click="close"><HubIcon name="x" /></button>
          </header>
          <label class="history-search">
            <HubIcon name="search" :size="16" />
            <input v-model.trim="query" ref="search" type="search" autofocus :placeholder="searchLabel" :aria-label="searchLabel" />
          </label>
          <p v-if="storageError" class="history-error" role="alert">{{ storageError }}</p>
          <div ref="scroll" class="history-rows" :inert="!!deletion">
            <template v-if="current && matches(current)">
              <h3>{{ label('当前对话', 'Current conversation') }}</h3>
              <div class="history-item current">
                <button class="history-row" type="button" @click="close">
                  <strong>{{ current.name }}</strong>
                  <small>{{ info(current) }}</small>
                </button>
                <button type="button" class="history-save" :disabled="inert" @click="endCurrentSession">
                  {{ label('结束并保存', 'End & save') }}
                </button>
              </div>
            </template>
            <div v-if="results.length" class="history-subhead">
              <h3>{{ label('已保存', 'Saved') }} · {{ results.length }}</h3>
              <button v-if="agent && !query" type="button" class="history-delete-all" :disabled="inert" @click="deletion = 'all'">
                {{ label('清空记录', 'Clear all') }}
              </button>
            </div>
            <div v-for="session in results" :key="session.id" class="history-item">
              <button type="button" class="history-row" :title="session.name" :disabled="inert" @click="openRecord(session.id)">
                <strong>{{ session.name }}</strong>
                <span>{{ preview(session) }}</span>
                <small>{{ info(session) }}</small>
              </button>
              <button type="button" :disabled="inert" :aria-label="deleteLabel + ' ' + session.name" :title="deleteLabel" @click="deletion = session">
                <HubIcon name="trash" :size="16" />
              </button>
            </div>
            <p v-if="!results.length && (!current || !matches(current))" class="history-empty">
              {{ query ? label('没有匹配的对话', 'No matches') : label('还没有会话记录', 'No conversations yet') }}
            </p>
          </div>
          <Transition name="history-confirm">
            <div v-if="deletion" class="history-confirmation" role="alert">
              <strong>{{ deletion === 'all' ? label('清空全部已保存的会话？', 'Clear all saved conversations?') : label('删除这段会话？', 'Delete this conversation?') }}</strong>
              <span v-if="deletion !== 'all'">{{ deletion.name }}</span>
              <div>
                <button type="button" @click="deletion = null">{{ label('取消', 'Cancel') }}</button>
                <button type="button" :disabled="inert" @click="remove">{{ deleteLabel }}</button>
              </div>
            </div>
          </Transition>
        </section>
      </dialog>
    </Teleport>
  </div>
</template>

<script setup>
import { computed, inject, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import HubIcon from './HubIcon.vue'
import { AGENT_TOOL_CHOICES } from '../utils/agentEvents.js'

const props = defineProps({
  agent: Boolean, inert: Boolean, messages: { type: Array, default: () => [] },
  lastTool: String, lastPrompt: String
})
const emit = defineEmits(['load-session', 'clear-session', 'new-session', 'recent'])
const lang = inject('currentLang', ref('zh-CN'))
const page = inject('hubPage', ref(''))
const label = (zh, en) => lang.value === 'en-US' ? en : zh
const newLabel = computed(() => label('新建会话', 'New conversation'))
const heading = computed(() => props.agent ? label('Agent 会话记录', 'Agent history') : label('会话记录', 'Chat history'))
const closeLabel = computed(() => label('关闭', 'Close'))
const searchLabel = computed(() => label('搜索会话标题', 'Search conversation titles'))
const deleteLabel = computed(() => label('删除', 'Delete'))

// Keep the original chat and Agent namespaces separate, including their counters.
const key = props.agent ? 'castorice_agent_sessions' : 'castorice_sessions'
const counterKey = props.agent ? 'castorice_agent_counter' : 'castorice_session_counter'
const storageError = ref('')
const saved = shallowRef([])
let counter = 0
let readable = false
try {
  counter = Number(localStorage.getItem(counterKey)) || 0
  const records = JSON.parse(localStorage.getItem(key) || '[]')
  if (!Array.isArray(records) || !records.every(item => item?.id && Array.isArray(item.messages))) throw Error()
  saved.value = records
  readable = true
} catch {
  storageError.value = label('无法读取本机会话记录，已保留原数据。', 'History could not be read. Original data preserved.')
}
function persist(records) {
  if (!readable) return false
  try {
    localStorage.setItem(counterKey, String(counter))
    localStorage.setItem(key, JSON.stringify(records))
    saved.value = records
    storageError.value = ''
    return true
  } catch {
    storageError.value = label('未能保存本次更改，请检查本地存储空间。', 'Could not save changes. Check local storage.')
    return false
  }
}
const active = ref(null)
watch(() => props.messages[0], first => {
  if (!first) active.value = null
  else if (!active.value) active.value = {
    id: (props.agent ? 'agent_' : 'session_') + (first.id || Date.now() + '_' + counter++),
    startTime: first.createdAt || Date.now()
  }
}, { immediate:true })
const current = computed(() => {
  if (!active.value || !props.messages.length) return null
  const title = props.messages.find(m => m.role === 'user')?.content?.trim() || newLabel.value
  const session = {
    ...active.value, name: title.length > 26 ? title.slice(0,26) + '…' : title,
    messages:props.messages, endTime:null
  }
  if (props.agent) {
    session.lastTool = props.lastTool
    session.lastPrompt = props.lastPrompt
    session.messageCount = Math.ceil(props.messages.filter(m => m.role !== 'tool').length / 2)
  }
  return session
})
function timestamp(session) {
  return new Date(session.endTime || session.messages.at(-1)?.createdAt || session.startTime).getTime() || 0
}
const recent = computed(() => (current.value ? [current.value,...saved.value] : saved.value)
  .slice(0,3).map(session => ({ id:session.id, title:session.name, timestamp:timestamp(session) })))
watch(recent, value => emit('recent', value), { immediate:true })
function preview(session) {
  const text = session.messages.findLast(m => m.role !== 'tool')?.content || ''
  return text.slice(0,90).replace(/[\s\u200B-\u200F\uFEFF\uFFFC]+/g,' ').trim() || label('暂无消息','No messages')
}
function info(session) {
  const tool = AGENT_TOOL_CHOICES.find(item => item[0] === session.lastTool)
  const time = timestamp(session)
  return [
    time && new Date(time).toLocaleString(lang.value, { dateStyle:'medium', timeStyle:'short' }),
    props.agent ? (session.messageCount || 0) + label(' 轮',' turns') : session.messages.length + label(' 条消息',' messages'),
    tool?.[lang.value === 'en-US' ? 2 : 1]
  ].filter(Boolean).join(' · ')
}
const query = ref('')
const matches = session => !query.value || session.name?.toLocaleLowerCase().includes(query.value.toLocaleLowerCase())
const results = computed(() => saved.value.filter(matches))
const deletion = shallowRef(null)
function remove() {
  if (!deletion.value || props.inert) return
  if (persist(deletion.value === 'all' ? [] : saved.value.filter(s => s !== deletion.value))) deletion.value = null
}
function saveCurrent(others) {
  if (!current.value) return persist(others)
  const records = [{ ...current.value, messages:[...props.messages], endTime:Date.now() },
    ...others.filter(record => record.id !== current.value.id)]
  return persist(props.agent ? records.slice(0,15) : records)
}
function endCurrentSession() {
  if (props.inert || !current.value) return
  if (!saveCurrent(saved.value)) return show()
  active.value = null
  emit('clear-session')
  close()
}
function startNewSession() {
  if (props.inert) return
  if (current.value && !saveCurrent(saved.value)) return show()
  active.value = null
  emit('new-session')
  close()
}
function openRecord(id) {
  if (props.inert || !id) return false
  if (current.value?.id === id) { close(); return true }
  const session = saved.value.find(record => record.id === id)
  if (!session) return false
  if (!saveCurrent(saved.value.filter(record => record !== session))) { show(); return false }
  active.value = { id:session.id, startTime:session.startTime }
  emit('load-session', [...session.messages])
  close()
  return true
}
defineExpose({ startNewSession, endCurrentSession, openRecord })

const dialog = ref(null)
const trigger = ref(null)
const scroll = ref(null)
const search = ref(null)
const visible = ref(false)
let closingTimer
function show() {
  if (props.inert || !dialog.value) return
  clearTimeout(closingTimer)
  if (!dialog.value.open) {
    query.value = ''
    deletion.value = null
    dialog.value.showModal()
    scroll.value.scrollTop = 0
    // Ensure the slide starts at the drawer edge even on the first opening.
    dialog.value.getBoundingClientRect()
  }
  visible.value = true
  nextTick(() => search.value?.focus({ preventScroll:true }))
}
function close() {
  if (!dialog.value?.open) return
  visible.value = false
  clearTimeout(closingTimer)
  const reduce = document.documentElement.classList.contains('reduce-motion') || matchMedia('(prefers-reduced-motion:reduce)').matches
  closingTimer = setTimeout(finish, reduce ? 0 : 360)
}
function cancel() {
  if (deletion.value) deletion.value = null
  else close()
}
function finish(event) {
  if (event && event.propertyName !== 'transform') return
  if (!visible.value) dialog.value?.close()
}
function onClose() {
  if (dialog.value?.open) return
  clearTimeout(closingTimer)
  visible.value = false
  deletion.value = null
  if (trigger.value?.offsetWidth && !trigger.value.closest('[inert]')) trigger.value.focus({ preventScroll:true })
}
watch([page, () => props.inert], () => {
  visible.value = false
  finish()
})
onBeforeUnmount(() => { clearTimeout(closingTimer); dialog.value?.close() })
</script>

<style scoped>
.history-controls,.history-panel header,.history-item,.history-subhead,.history-search { display:flex; align-items:center; gap:6px; }
.history-controls button,.history-panel button {
  padding:0; min-width:32px; min-height:32px; border:0; border-radius:10px; color:var(--hub-muted);
  display:grid; place-items:center; cursor:pointer; background:transparent; font:inherit;
  transition:background-color .24s, color .24s;
}
.history-controls button:not(:disabled):hover,.history-panel button:not(:disabled):hover { color:var(--hub-text); background:var(--hub-hover); }
button:disabled { opacity:.5; cursor:not-allowed; }
.history-drawer {
  border:1px solid var(--hub-edge); border-radius:23px; padding:0; margin:12px 12px 12px auto;
  background:var(--hub-raised); backdrop-filter:blur(26px) saturate(130%); color:var(--hub-text);
  width:min(384px,100vw - 24px); height:calc(100dvh - 24px); max-height:none; max-width:none;
  box-shadow:-18px 16px 65px #05081957; overflow:hidden; opacity:0; transform:translateX(48px);
  transition:opacity .24s, transform .31s var(--hub-ease);
}
.history-drawer.visible { opacity:1; transform:none; }
.history-drawer::backdrop { background:#090d2700; transition:background-color .28s; }
.history-drawer.visible::backdrop { background:#090d274d; }
.history-panel { display:flex; flex-direction:column; gap:14px; padding:17px; height:100%; }
.history-panel header { gap:10px; }
.history-panel h2 { margin:0; flex:1; font-size:1.03rem; font-weight:600; }
.history-search { flex:none; gap:9px; background:#0e163d40; color:var(--hub-muted); border:1px solid var(--hub-line); padding:0 11px; border-radius:12px; }
.history-search:focus-within { border-color:var(--hub-accent); }
.history-search input { background:none; font:inherit; color:inherit; padding:9px 0; font-size:.9rem; width:100%; outline:none; border:0; }
.history-search input::placeholder { color:var(--hub-muted); }
.history-rows { min-height:0; flex:1; overflow:auto; overscroll-behavior:contain; }
.history-error,.history-empty { font-size:.9rem; color:var(--hub-muted); text-align:center; margin:14px 0; }
.history-error { color:var(--hub-warn); }
.history-panel h3 { font-size:.82rem; color:var(--hub-accent); font-weight:500; margin:8px 0; }
.history-item { margin-bottom:4px; padding:4px; border-radius:14px; border:1px solid transparent; }
.history-item.current { border-color:var(--hub-line); background:var(--hub-hover); margin-bottom:18px; }
.history-item:hover { background:#c9d5ff09; }
.history-subhead { justify-content:space-between; }
.history-panel .history-row { min-width:0; flex:1; display:flex; flex-direction:column; align-items:stretch; text-align:start; gap:5px; padding:9px; }
.history-row > * { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.history-row strong { color:var(--hub-text); font-weight:550; font-size:.92rem; }
.history-row span { font-size:.81rem; }
.history-row small { opacity:.9; font-size:.75rem; }
.history-panel .history-save,.history-panel .history-delete-all { padding:3px 8px; font-size:.8rem; }
.history-confirmation { padding:13px; border:1px solid var(--hub-edge); border-radius:14px; background:var(--hub-surface); font-size:.86rem; }
.history-confirmation span { display:block; overflow-wrap:anywhere; margin-block:6px; }
.history-confirmation div { display:flex; justify-content:flex-end; gap:8px; }
.history-confirmation button { padding:4px 11px; }
.history-confirmation button:last-child { color:#ffb5be; background:#fd8da319; }
.history-confirm-enter-active,.history-confirm-leave-active { transition:opacity .22s,transform .32s var(--hub-ease); }
.history-confirm-enter-from,.history-confirm-leave-to { opacity:0; transform:translateY(12px); }
</style>
