<template>
  <form class="composer" @submit.prevent="handleSubmit">
    <textarea ref="textarea" v-model="input" class="composer-text" rows="1"
      :placeholder="placeholder || label('和遐蝶聊聊…', 'Message Castorice…')" :title="keyTip"
      :aria-label="label('消息输入框', 'Message input')" :disabled="disabled" @keydown="handleKeydown" />
    <div class="composer-body">
      <button type="button" class="attach-button" @click="fileInput?.click()" :disabled="disabled || isUploading"
        :aria-label="uploadLabel" :title="uploadLabel">
        <HubIcon :name="isUploading ? 'refresh' : 'attach'" :class="{ spinning:isUploading }" :size="18" />
      </button>
      <div class="composer-tools"><slot name="tools" /></div>
      <button v-if="canStop" type="button" class="stop-button" @click="emit('stop')"
        :aria-label="label('停止生成', 'Stop generating')" :title="label('停止生成', 'Stop generating')">
        <HubIcon name="stop" :size="16" />
      </button>
      <button v-if="!canStop || (!disabled && input.trim())" type="submit" class="submit-button"
        :disabled="disabled || isUploading || !input.trim()" :aria-label="label('发送消息', 'Send message')" :title="keyTip">
        <HubIcon name="send" :size="17" />
      </button>
    </div>
    <input ref="fileInput" type="file" multiple hidden :accept="accept" @change="handleFiles" />
  </form>
</template>

<script setup>
import HubIcon from './HubIcon.vue'
import { ref, computed, inject, nextTick, watch, onMounted, onBeforeUnmount } from 'vue'
const props = defineProps({
  accept: { type: String, default: '.pdf,.docx,.xlsx,.xls,.mp4,.webm,.txt,.md,.json,.csv,.py,.js,.ts,.vue,.html,.css,.java,.cpp,.c,.go,.rs,.png,.jpg,.jpeg,.gif,.webp,.bmp' },
  modelValue: { type: String, default: undefined },
  disabled: Boolean, isUploading: Boolean, canStop: Boolean,
  placeholder: { type: String, default: '' }
})
const emit = defineEmits(['send', 'upload', 'stop', 'update:modelValue'])
const lang = inject('currentLang', ref('zh-CN'))
const appearance = inject('appAppearance', ref({send_key:'enter'}))
const label = (zh, en) => lang.value === 'en-US' ? en : zh
const hubPage = inject('hubPage', ref('chat'))
const uploadLabel = computed(() => props.isUploading ? label('正在上传', 'Uploading') : label('上传文件', 'Upload files'))
const keyTip = computed(() => appearance.value.send_key === 'ctrl-enter'
  ? label('Ctrl + Enter 发送 · Enter 换行', 'Ctrl + Enter to send · Enter for a new line')
  : label('Enter 发送 · Shift + Enter 换行', 'Enter to send · Shift + Enter for a new line'))
const localInput = ref('')
const input = computed({ get: () => props.modelValue ?? localInput.value, set: value => { localInput.value = value; emit('update:modelValue', value) } })
const textarea = ref(null)
const fileInput = ref(null)
function resize() {
  if (!textarea.value?.clientWidth) return
  textarea.value.style.height = 'auto'
  textarea.value.style.height = Math.min(textarea.value.scrollHeight, 160) + 'px'
}
function focus() {
  nextTick(() => {
    resize()
    textarea.value?.focus({ preventScroll:true })
  })
}
defineExpose({ focus })
watch([input, hubPage, inject('hubReady', ref(true))], resize, { flush:'post' })
let observer
onMounted(() => {
  resize()
  let previousWidth = textarea.value?.clientWidth
  observer = new ResizeObserver(() => {
    const width = textarea.value?.clientWidth
    if (width && width !== previousWidth) {
      previousWidth = width
      resize()
    }
  })
  if (textarea.value) observer.observe(textarea.value)
})
onBeforeUnmount(() => observer?.disconnect())
function handleKeydown(event) {
  const send = appearance.value.send_key === 'ctrl-enter' ? event.ctrlKey || event.metaKey : !event.shiftKey
  if (event.key === 'Enter' && send && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault()
    handleSubmit()
  }
}
function handleSubmit() {
  const text = input.value.trim()
  if (!text || props.disabled || props.isUploading) return
  emit('send', text)
  input.value = ''
}
function handleFiles(event) {
  if (event.target.files?.length) emit('upload', event.target.files)
  event.target.value = ''
}
</script>

<style scoped>
.composer {
  flex:none; width:min(100%, 880px); margin-inline:auto; padding:12px 12px 10px; min-width:0;
  border:1px solid var(--hub-edge); border-radius:19px; color:var(--hub-text);
  background:linear-gradient(130deg,rgba(185,189,241,.07),transparent 68%),rgba(16,22,46,var(--chat-alpha,.52));
  box-shadow:0 10px 30px #070c231f, inset 0 1px 0 #ecefff0a;
  transition:background-color .25s, border-color .25s, box-shadow .25s;
}
.composer:focus-within {
  background-color:rgba(16,22,46,var(--chat-alpha-focus,.64)); border-color:#cfbfffab;
  box-shadow:0 7px 25px #12083736,0 0 0 3px #c5b6ff0c;
}
.composer-text {
  display:block; width:100%; height:26px; min-height:26px; max-height:min(160px,25vh); margin:0; padding:0 6px;
  resize:none; background:none; color:inherit; font:inherit; font-size:var(--message-font-size,1rem); line-height:1.55; border:0;
  outline:none; box-shadow:none; border-radius:0; scrollbar-width:thin;
}
.composer-text:focus-visible { outline:none; }
.composer-text::placeholder { color:var(--hub-muted); }
.composer-body,.composer-tools { display:flex; align-items:center; gap:7px; }
.composer-body { margin-top:9px; }
.composer-tools { flex:1; min-width:0; flex-wrap:wrap; }
.composer-body > button {
  display:grid; place-items:center; width:34px; height:34px; flex:none; padding:0;
  border:0; border-radius:50%; background:transparent; color:var(--hub-muted); cursor:pointer;
  transition:color .2s,opacity .2s,transform .25s var(--hub-ease),background-color .2s;
}
.composer-body > .attach-button:hover:not(:disabled) { color:var(--hub-text); background:var(--hub-hover); }
.composer-body > .submit-button { background:linear-gradient(135deg,#e9d8ff,#afa8f8); color:#201a46; }
.composer-body > .submit-button:disabled { background:var(--hub-hover); color:var(--hub-muted); }
.composer-body > .stop-button { background:var(--hub-hover); color:var(--hub-text); border:1px solid var(--hub-edge); }
.composer-body > button:hover:not(:disabled) { transform:translateY(-1px); }
.composer-body > button:active:not(:disabled) { transform:scale(.95); }
.composer-body > button:disabled { opacity:.62; cursor:not-allowed; }
.spinning { animation:spin 1.3s linear infinite; }
@keyframes spin { to { transform:rotate(360deg) } }
@media (prefers-reduced-motion: reduce) { .spinning { animation:none; } }
</style>
