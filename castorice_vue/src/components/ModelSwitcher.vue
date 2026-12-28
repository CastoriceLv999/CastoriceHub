<template>
  <div class="model-switcher">
    <button ref="anchor" type="button" class="model-trigger" :class="{ warning:error }" :title="error || notice || activeName"
      :aria-label="label + ' · ' + activeName" aria-haspopup="dialog" :aria-expanded="expanded" @click="toggle">
      <HubIcon :name="error ? 'alert' : adaptive ? 'sparkles' : cloudAgent || !local ? 'cloud' : 'monitor'" :size="15" />
      <span>{{ activeName }}</span>
      <HubIcon class="model-down" name="down" :size="13" />
    </button>
    <Teleport to="body">
      <Transition name="model-pop">
        <section v-if="expanded" ref="panel" class="model-popover" role="dialog" :aria-label="label + ' · 模型与连接'"
          :style="position" tabindex="-1" @keydown.esc.stop.prevent="close(true)">
          <header>
            <strong>{{ label }} · 模型与连接</strong>
            <button type="button" aria-label="关闭" title="关闭" @click="close(true)"><HubIcon name="x" :size="16" /></button>
          </header>
          <template v-if="route">
            <label v-if="module === 'agent' && application.config?.coordination">
              运行模式
              <select :value="mode" :disabled="disabled || saving" aria-label="Agent 运行模式" @change="changeMode">
                <option value="local">本机推理</option>
                <option value="offline">完全离线</option>
                <option value="hybrid">云端＋本地</option>
                <option value="cloud">纯云端 · 百炼</option>
                <option value="modelbest">纯云端 · 面壁</option>
              </select>
            </label>
            <template v-if="adaptive">
              <p>智能调度 · {{ destination }} · {{ hybridProvider }}</p>
              <p>{{ hybridModel }}</p>
            </template>
            <p v-else-if="cloudAgent && mode === 'modelbest'">
              {{ application.config.coordination.modelbest_model }} · {{ application.config.modelbest.tools_verified ? '面壁云端' : '仅对话 · 请在详细设置中验证工具' }}
            </p>
            <p v-else-if="cloudAgent">{{ application.config.coordination.cloud_model }} · 百炼按量计费</p>
            <template v-else>
              <label>连接
                <select v-model="connection" :disabled="disabled || saving" aria-label="当前功能连接" @change="changeConnection">
                  <option v-for="item in connections" :key="item.id" :value="item.id">{{ item.name }}</option>
                </select>
              </label>
              <label>模型
                <select v-if="connection==='modelbest_cn'" v-model="model" :disabled="disabled || saving" aria-label="面壁视觉模型" @change="commit">
                  <option v-for="id in application.config.modelbest.vision" :value="id" :key="id">{{ id }}</option>
                </select>
                <select v-else-if="local" v-model="model" :disabled="disabled || saving" aria-label="当前功能模型" @change="commit">
                  <option v-if="model && !listed" :value="model">{{ model }}{{ application.models[connection] ? '（本机没有或不适用）' : '' }}</option>
                  <option v-for="item in choices" :key="item.id" :value="item.id">{{ item.id }}</option>
                </select>
                <input v-else v-model="model" :list="listId" :disabled="disabled || saving" aria-label="当前功能模型"
                  @input="application.pendingRoutes[module]=true" @keydown.enter.prevent="commit" placeholder="输入模型名称" />
              </label>
              <datalist :id="listId"><option v-for="item in choices" :key="item.id" :value="item.id" /></datalist>
              <div v-if="application.pendingRoutes[module]" class="apply-row">
                <button type="button" :disabled="saving" @click="cancel">取消切换</button>
                <button type="button" :disabled="disabled || saving || !model.trim()" @click="commit"><HubIcon name="check" :size="15" /> 应用</button>
              </div>
            </template>
          </template>
          <p v-if="error" class="error" role="alert">{{ error }}</p>
          <p v-else-if="notice" class="notice" role="status">{{ notice }}</p>
          <footer>
            <button v-if="adaptive" type="button" :disabled="disabled || capabilities.loading" @click="refreshCapabilities('zh-CN', fetchStatus, true)">
              <HubIcon name="refresh" :size="14" />重新检测
            </button>
            <button v-else-if="route && !cloudAgent" type="button" :disabled="disabled || saving" @click="refresh"><HubIcon name="refresh" :size="14" />刷新模型</button>
            <button type="button" :disabled="saving" @click="openSettings"><HubIcon name="settings" :size="15" />{{ route ? '详细设置' : '配置连接与模型' }}</button>
          </footer>
        </section>
      </Transition>
    </Teleport>
  </div>
</template>

<script setup>
import { computed, ref, watch, inject, nextTick, onBeforeUnmount } from 'vue'
import HubIcon from './HubIcon.vue'
import { capabilities, refreshCapabilities } from '../composables/useAgentCapabilities.js'
const fetchStatus = (...args) => fetch(...args)
import { application, connectionAllowed, pickModel, refreshModels, routeFor, saveApplicationSettings, suitableModels } from '../composables/useApplicationSettings.js'
const props = defineProps({ module: { type: String, default: 'chat' }, disabled: Boolean })
const emit = defineEmits(['settings'])
const ask = inject('hubConfirm', async () => false)
const confirmSwitch = body => ask({ title:'切换推理服务', body, ok:'确认切换', cancel:'取消', danger:true })
const expanded = ref(false)
const anchor = ref(null)
const panel = ref(null)
const position = ref({})
const mode = computed(() => application.config?.coordination?.offline ? 'offline' : application.config?.coordination?.mode)
const hybridProvider = computed(() => application.config?.coordination?.hybrid_provider === 'modelbest' ? '面壁' : '百炼')
const hybridModel = computed(() => application.config?.coordination?.hybrid_provider === 'modelbest'
  ? application.config.coordination.modelbest_model : application.config.coordination.cloud_model)
const activeName = computed(() => {
  if (!route.value) return '配置连接与模型'
  if (saving.value) return '切换中…'
  if (adaptive.value) return '智能调度 · ' + hybridProvider.value
  if (cloudAgent.value) return mode.value === 'modelbest' ? '面壁 · ' + application.config.coordination.modelbest_model : '百炼 · ' + application.config.coordination.cloud_model
  if (application.pendingRoutes[props.module]) return '待确认切换'
  return (props.module === 'agent' && mode.value === 'offline' ? '离线 · ' : '') + (route.value.model || '选择模型')
})
let observer
function place() {
  if (!anchor.value || !panel.value) return
  const rect = anchor.value.getBoundingClientRect()
  if (!rect.width) return close()
  const gap = 10
  const upper = rect.top - 2 * gap
  const lower = window.innerHeight - rect.bottom - 2 * gap
  const up = upper > lower
  const left = Math.max(gap, Math.min(window.innerWidth - panel.value.offsetWidth - gap, rect.left))
  position.value = {
    left: left + 'px', maxHeight: Math.max(110, up ? upper : lower) + 'px',
    bottom: up ? (window.innerHeight - rect.top + gap) + 'px' : 'auto',
    top: up ? 'auto' : (rect.bottom + gap) + 'px',
    transformOrigin: up ? 'left bottom' : 'left top'
  }
}
function outside(event) {
  if (!saving.value && !panel.value?.contains(event.target) && !anchor.value?.contains(event.target)) close()
}
function close(restore = false) {
  expanded.value = false
  if (!saving.value && application.pendingRoutes[props.module] && route.value) cancel()
  if (restore) anchor.value?.focus({ preventScroll:true })
  observer?.disconnect()
  window.removeEventListener('resize', place)
  window.removeEventListener('scroll', place, true)
  document.removeEventListener('pointerdown', outside, true)
  document.removeEventListener('focusin', outside, true)
}
async function toggle() {
  if (expanded.value) return close(true)
  expanded.value = true
  await nextTick()
  if (!expanded.value || !panel.value) return
  place()
  observer = new ResizeObserver(place)
  observer.observe(anchor.value)
  window.addEventListener('resize', place)
  window.addEventListener('scroll', place, true)
  document.addEventListener('pointerdown', outside, true)
  document.addEventListener('focusin', outside, true)
  panel.value.focus({ preventScroll:true })
}
function openSettings() {
  close()
  emit('settings')
}
watch(inject('hubPage', ref('')), () => close())
watch(() => props.module, (_, old) => {
  if (old) application.pendingRoutes[old] = false
  close()
})
onBeforeUnmount(() => close())

const route = computed(() => routeFor(props.module))
const labels = { chat: '聊天', vision: '图片理解', document: '文档回答', embedding: '文档检索', agent: 'Agent', image: '生图', video: '视频' }
const label = computed(() => labels[props.module])
const connections = computed(() => (application.config?.connections || []).filter(c => connectionAllowed(props.module, c)))
const connection = ref(''), model = ref(''), error = ref(''), notice = ref(''), saving = ref(false)
const listId = computed(() => 'quick-models-' + props.module)
const adaptive = computed(() => props.module === 'agent' && application.config?.coordination?.mode === 'hybrid'
  && application.config.coordination.hybrid_strategy === 'adaptive' && !application.config.coordination.offline)
const destination = computed(() => ({local:'本机优先', cloud:'云端待确认', unavailable:'请检查连接'})[capabilities.data?.execution?.inference] || '检测中')
const cloudAgent = computed(() => props.module === 'agent' && ['modelbest','cloud'].includes(application.config?.coordination?.mode)
  && !application.config.coordination.offline)
const isLocal = id => application.config?.connections.find(c => c.id === id)?.provider === 'ollama'
const local = computed(() => isLocal(connection.value))
// The models on the chosen connection that suit this module (Ollama says what each model can do).
const choices = computed(() => suitableModels(props.module, application.models[connection.value] || []))
const listed = computed(() => choices.value.some(item => item.id === model.value))
const defaultModel = () => application.config?.default_models?.[props.module]
const noModel = () => `这个连接没有适合${label.value}的模型` + (props.module === 'agent' ? '（需要支持工具调用）' : '')
watch(route, value => {
  if (!value) return
  connection.value = value.connection; model.value = value.model; application.pendingRoutes[props.module] = false
  checkInstalled()
}, { immediate: true, deep: true })
watch(() => props.disabled, busy => { if (!busy) checkInstalled() })
// A local route must name an installed model that suits the module. If it does not, for example a
// cloud model name kept after switching connections, use one that does.
async function checkInstalled() {
  if (cloudAgent.value || adaptive.value) return
  const saved = route.value
  if (!saved || !isLocal(saved.connection) || props.disabled || saving.value) return
  try { if (!application.models[saved.connection]) await refreshModels(saved.connection) } catch { return }
  if (route.value !== saved || application.pendingRoutes[props.module] || props.disabled || saving.value || cloudAgent.value || adaptive.value) return
  const models = application.models[saved.connection]
  if (suitableModels(props.module, models).some(item => item.id === saved.model)) return
  const picked = pickModel(props.module, models, saved.model, defaultModel())
  if (!picked) { error.value = noModel(); return }
  model.value = picked
  if (await commit()) notice.value = (models.some(item => item.id === saved.model) ? `${saved.model} 不适合${label.value}` : `本机没有 ${saved.model}`) + `，已改用 ${picked}`
}
async function changeMode(event) {
  if (props.disabled || saving.value) return
  const chosen = event.target.value
  const previous = application.config
  event.target.value = mode.value
  const warnings = {
    modelbest:'后续请求、历史和随附内容将发送至面壁云端，限免及积分以官方当前价格为准。本机工具结果外发前会单独确认。继续切换？',
    cloud:'切换为纯云端？提问、历史和随附内容将发送到百炼并按用量计费。本机工具结果外发前会单独确认。'
  }
  saving.value = true
  try {
    if (warnings[chosen] && !await confirmSwitch(warnings[chosen])) return
    if (previous !== application.config || props.disabled || !expanded.value) return
    cancel()
    const candidate = JSON.parse(JSON.stringify(application.config))
    candidate.coordination.offline = chosen === 'offline'
    if (!candidate.coordination.offline) candidate.coordination.mode = chosen
    error.value = ''; notice.value = ''
    await saveApplicationSettings(candidate)
    notice.value = candidate.coordination.offline ? 'Agent 已完全离线' :
      candidate.coordination.mode === 'modelbest' ? '面壁云端 · 请在详细设置中核对价格和工具能力' :
      candidate.coordination.mode === 'cloud' ? '百炼云端推理 · 本机结果外发需确认' :
      candidate.coordination.mode === 'local' ? '本机推理 · 公开联网需逐次确认' :
      candidate.coordination.hybrid_strategy === 'adaptive' ? '按任务选择推理位置 · 外发前确认' :
      '云端复核前会请求确认 · ' + candidate.coordination.cloud_model
  } catch (e) { error.value = e.message }
  finally { saving.value = false }
}
async function commit() {
  if (!route.value || !model.value?.trim() || props.disabled || saving.value) return false
  const origin = route.value
  const module = props.module
  application.pendingRoutes[module] = true
  error.value = ''; notice.value = ''; saving.value = true
  try {
    const target = application.config.connections.find(c => c.id === connection.value)
    const previous = application.config.connections.find(c => c.id === route.value.connection)
    if (previous?.provider === 'ollama' && target?.provider !== 'ollama' && !await confirmSwitch('切换到云端后，后续请求会发送当前对话及相关附件。是否继续？')) { cancel(); return false }
    const candidate = JSON.parse(JSON.stringify(application.config))
    if (origin !== route.value || props.disabled || module !== props.module) return false
    candidate.modules[module] = { connection: connection.value, model: model.value.trim() }
    await saveApplicationSettings(candidate)
    application.pendingRoutes[module] = false
    return true
  } catch (e) {
    if (route.value) cancel()
    error.value = e.message
    return false
  } finally {
    if (module !== props.module || props.disabled || !expanded.value) application.pendingRoutes[module] = false
    saving.value = false
  }
}
function cancel() { connection.value=route.value.connection;model.value=route.value.model;application.pendingRoutes[props.module]=false;error.value='' }
// Choosing another connection reads its models and switches to one that suits this module.
async function changeConnection() {
  const chosen = connection.value
  const previousRoute = route.value
  if (chosen === 'modelbest_cn') {
    model.value = application.config.modelbest.vision[0] || ''
    if (!model.value) { cancel(); error.value = noModel(); return }
    await commit()
    return
  }
  application.pendingRoutes[props.module] = true; error.value = ''; notice.value = ''
  let models
  try { models = (await refreshModels(chosen)).models } catch (e) { if (connection.value === chosen) { model.value = ''; error.value = e.message } return }
  if (connection.value !== chosen || route.value !== previousRoute || !expanded.value) return
  model.value = pickModel(props.module, models, model.value, defaultModel()) || ''
  if (!model.value) { error.value = noModel(); return }
  await commit()
}
async function refresh() { try { await refreshModels(connection.value); error.value = '' } catch (e) { error.value = e.message } }
</script>
<style scoped>
.model-switcher { min-width:0; max-width:100%; display:flex; }
.model-switcher .model-trigger {
  display:inline-flex; align-items:center; gap:7px; max-width:min(245px,100%); min-width:0; min-height:31px;
  color:var(--hub-text); border:1px solid var(--hub-line); background:var(--hub-hover); border-radius:11px; padding:5px 9px;
  font:inherit; font-size:.83rem; cursor:pointer; transition:background-color .24s,border-color .24s;
}
.model-trigger svg { flex:none; }
.model-trigger span { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.model-trigger:hover,.model-trigger[aria-expanded=true] { border-color:var(--hub-edge); }
.model-trigger.warning svg:first-child { color:var(--hub-warn); }
.model-down { transition:transform .26s var(--hub-ease); }
.model-trigger[aria-expanded=true] .model-down { transform:rotate(180deg); }
.model-popover {
  position:fixed; z-index:120; width:min(342px,100vw - 20px); padding:14px;
  display:grid; gap:12px; overflow:auto; overscroll-behavior:contain;
  border:1px solid var(--hub-edge); border-radius:19px; outline:0;
  background:var(--hub-raised); color:var(--hub-text); font-size:.88rem;
  box-shadow:0 20px 64px #03072270; backdrop-filter:blur(23px) saturate(125%);
}
.model-popover header,.model-popover footer,.apply-row { display:flex; align-items:center; justify-content:space-between; gap:10px; }
.model-popover header strong { font-size:.96rem; font-weight:550; }
.model-popover footer { border-top:1px solid var(--hub-line); padding-top:9px; }
.model-popover footer button:last-child { margin-left:auto; }
.model-popover input,.model-popover select,.model-popover button {
  font:inherit; color:var(--hub-text); background:transparent; border:1px solid var(--hub-line); border-radius:10px;
  min-width:0; max-width:100%; padding:8px; cursor:pointer;
}
.model-popover select,.model-popover input { width:100%; background:#0b132e57; }
.model-popover option { color:var(--hub-text); background:#1a2039; }
.model-popover label { display:grid; align-items:center; grid-template-columns:4.5em minmax(0,1fr); color:var(--hub-muted); }
.model-popover button { display:inline-flex; align-items:center; gap:6px; color:var(--hub-muted); border:0; padding:7px; }
.model-popover :disabled { opacity:.58; cursor:not-allowed; }
.model-popover button:hover:not(:disabled),.apply-row button:last-child { background:var(--hub-hover); color:var(--hub-text); }
.model-popover p { margin:0; overflow-wrap:anywhere; line-height:1.6; color:var(--hub-muted); }
.model-popover p.error { color:var(--hub-warn); }
.model-pop-enter-active,.model-pop-leave-active { transition:opacity .22s,transform .32s var(--hub-ease); }
.model-pop-enter-from,.model-pop-leave-to { opacity:0; transform:scale(.96); }
.model-pop-leave-active { pointer-events:none; }
@media (max-width:620px) { .model-switcher .model-trigger { max-width:min(154px,100%); } }
</style>
