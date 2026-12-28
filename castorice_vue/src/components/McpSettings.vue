<template>
  <section class="mcp-settings">
    <h3>管理服务</h3>
    <p>每次操作都需单独确认。托管工具和内置服务自动启停，手动添加的 HTTP 服务由你启动和停止。</p>
    <p v-if="offline" class="warn">完全离线模式下，所有 MCP 服务均不可用。</p>
    <p v-if="error" role="alert" class="warn">{{ error }}</p>
    <p v-if="operationError" role="alert" class="warn">{{ operationError }}</p>
    <h4 v-if="addons.length">托管工具</h4>
    <article v-for="item in addons" :key="item.id" class="module-card">
      <header>
        <h4>{{ item.title }} <small>v{{ item.version }}</small></h4>
        <button type="button" v-if="item.installed" :disabled="locked || editing || !!installing || !!busy || full(item)"
          @click="editor?.selectPackage(item)">{{ configured(item) ? '管理授权' : '选择工具' }}</button>
      </header>
      <p>{{ item.description }}</p>
      <code v-if="configured(item)">/mcp {{ configured(item).id }} {{ item.example }}</code>
      <small v-else-if="full(item)">最多可添加 8 个服务，请先移除不用的服务。</small>
      <McpInstallControl :item="item" :disabled="locked || !!busy || editing" :installing="installing" @manage="manage" />
    </article>
    <CustomMcpSettings v-if="Array.isArray(custom)" ref="editor" :model-value="custom" :offline="offline"
      @update:model-value="emit('update:custom', $event)" @editing="onEditing" />
    <h4>内置服务</h4>
    <p>在 Agent 中选择工具或输入下方命令，也可在「模型与 API → Agent 调度」允许智能选择内置 MCP。</p>
    <article v-for="item in servers" :key="item.id" class="module-card">
      <header>
        <h4>{{ item.title }} <small>v{{ item.version }}</small></h4>
        <label><input type="checkbox" :checked="modelValue[item.id]" @change="toggle(item.id, $event.target.checked)" />启用</label>
      </header>
      <p>{{ item.description }}</p>
      <code v-if="item.example">{{ item.example }}</code>
      <details><summary>允许调用的操作 · {{ item.methods.length }}</summary><code>{{ item.methods.join(' · ') }}</code></details>
      <div class="status">
        <span>{{ !item.enabled ? '已停用' : item.installed ? '按需启动' : '等待安装' }}</span>
        <button type="button" :disabled="!!busy || installing === item.id || !item.installed || !item.enabled || !modelValue[item.id] || locked" @click="test(item)">
          {{ busy === item.id ? '正在连接…' : '测试连接' }}
        </button>
      </div>
      <div v-if="item.id === 'playwright' && item.browser" class="browser-profile">
        <strong>Hub 专用浏览器</strong>
        <p>在专用窗口中自行登录，后续任务可复用登录状态。关闭窗口会保留数据，清除会退出所有专用窗口中的账号。个人浏览器不受影响。</p>
        <div class="status">
          <span>{{ item.browser.busy ? '正在执行' : item.browser.open ? '会话已启动' : item.browser.saved ? '已保留配置' : '尚无配置' }}</span>
          <button type="button" :disabled="!!busy || !item.browser.open" @click="profile('close')">关闭专用窗口</button>
          <button type="button" :disabled="!!busy || item.browser.busy || !item.browser.saved" @click="profile('clear')">清除专用数据</button>
        </div>
      </div>
      <p v-if="feedback[item.id]" role="status">{{ feedback[item.id] }}</p>
      <p v-if="!!modelValue[item.id] !== item.enabled && !offline">保存设置后生效。</p>
      <McpInstallControl v-if="item.package_source" :item="item" :disabled="locked || !!busy" :installing="installing" @manage="manage" />
      <code v-else-if="!item.installed">.\scripts\setup-mcp.ps1 -Service {{ item.id }}</code>
    </article>
    <p>开关在保存设置后生效。测试连接只执行握手与工具发现。经确认读取的内容将用于本机推理并记入会话，可能包含文档标题或其他隐私信息。</p>
  </section>
</template>

<script setup>
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { settingsRequest } from '../composables/useApplicationSettings.js'
import { refreshCapabilities } from '../composables/useAgentCapabilities.js'
import CustomMcpSettings from './CustomMcpSettings.vue'
import McpInstallControl from './McpInstallControl.vue'
const props = defineProps({ modelValue: Object, custom: Array, offline: Boolean })
const ask = inject('hubConfirm')
const emit = defineEmits(['update:modelValue', 'update:custom', 'editing'])
const servers = ref([]), busy = ref(''), error = ref(''), feedback = ref({})
const addons = ref([]), online = ref(true), installing = ref(''), editor = ref(null), editing = ref(false)
const operationError = ref('')
const currentLang = inject('currentLang', ref('zh-CN'))
const locked = computed(() => props.offline || !online.value)
const configured = item => props.custom?.find(service => service.url === 'managed:' + item.id)
const full = item => !configured(item) && props.custom?.length >= 8
let timer, sequence = 0, closed = false
function onEditing(value) {
  editing.value = value
  emit('editing', value)
}
async function load() {
  const request = ++sequence
  clearTimeout(timer)
  try {
    const data = await settingsRequest('/mcp', { cache: 'no-store' })
    if (closed || request !== sequence) return
    error.value = ''
    servers.value = data.servers
    addons.value = data.addons || []
    online.value = data.online !== false
    if (installing.value && !data.installing) refreshCapabilities(currentLang.value)
    installing.value = data.installing || ''
  } catch (e) {
    if (request === sequence) error.value = e.message
  } finally {
    if (!closed && request === sequence) timer = setTimeout(load, installing.value ? 900 : 6000)
  }
}
async function profile(action) {
  const clear = action === 'clear'
  if (!(await ask({
    title: clear ? '清除专用浏览器数据？' : '关闭专用浏览器？',
    body: clear ? '关闭 Hub 专用窗口并删除其登录信息、历史记录和站点数据？此操作无法撤销。' : '关闭 Hub 专用窗口并停止当前播放？',
    ok: clear ? '关闭并清除' : '关闭窗口', cancel: '取消', danger: clear,
  }))) return
  busy.value = 'profile'
  operationError.value = ''
  try {
    await settingsRequest('/mcp/playwright/profile', {
      method: 'POST', headers: { 'X-Castorice-Settings': '1', 'Content-Type': 'application/json' },
      body: JSON.stringify(clear ? { action, confirm: 'clear-hub-profile' } : { action }),
    })
    feedback.value.playwright = clear ? '已清除专用浏览器数据。' : '已关闭专用窗口。'
    await load()
  } catch (e) {
    operationError.value = e.message
  } finally {
    busy.value = ''
  }
}
async function manage(item, cancel) {
  busy.value = 'manage'
  operationError.value = ''
  feedback.value[item.id] = ''
  try {
    await settingsRequest('/mcp/' + encodeURIComponent(item.id) + '/install', {
      method: 'POST', headers: { 'X-Castorice-Settings': '1', 'Content-Type': 'application/json' },
      body: JSON.stringify(cancel ? { cancel: item.job.token } : { version: item.version }),
    })
    installing.value = item.id
  } catch (e) { operationError.value = e.message }
  finally { busy.value = ''; await load() }
}
function toggle(key, value) {
  emit('update:modelValue', { ...props.modelValue, [key]: value })
}
async function test(item) {
  busy.value = item.id
  feedback.value[item.id] = ''
  try {
    const result = await settingsRequest('/mcp/' + encodeURIComponent(item.id) + '/test', { method: 'POST', headers: { 'X-Castorice-Settings': '1' } })
    feedback.value[item.id] = '握手成功 · 已核对 ' + result.methods.length + ' 个工具'
  } catch (e) { feedback.value[item.id] = e.message }
  finally { busy.value = '' }
}
onMounted(load)
onBeforeUnmount(() => { closed = true; clearTimeout(timer) })
watch(() => [props.modelValue, props.offline], () => { feedback.value = {}; load() })
</script>

<style scoped>
.mcp-settings { min-width: 0; }
header, .status { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
header h4 { margin: 0; }
header small, .status { color: var(--hub-muted); font-size: 12px; font-weight: 400; }
header label { display: inline-flex; align-items: center; gap: 6px; }
code { display: block; border-radius: 8px; background: var(--settings-control); color: var(--hub-text); padding: 10px 12px; overflow-wrap: anywhere; }
.status { margin-top: 12px; }
details { margin-top: 10px; font-size: 13px; color: var(--hub-muted); }
summary { cursor: pointer; margin-bottom: 6px; }
.warn { color: var(--hub-warn); }
</style>
