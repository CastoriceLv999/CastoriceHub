<template>
  <section class="md-panel" :aria-busy="busy" aria-labelledby="md-link-heading">
    <div class="heading">
      <h3 id="md-link-heading">Castorice Studio 接入</h3>
      <span v-if="info" class="badge" :class="{ on: info.enabled }">{{ info.enabled ? '已启用' : '未启用' }}</span>
      <button type="button" :disabled="busy" @click="load">刷新</button>
    </div>
    <p>允许同一台电脑上的 Studio 调用 Agent。使用时请保持 Castorice Hub 运行。两边共用“模型与 API”中已保存的 Agent 模型和费用上限。</p>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-if="notice" role="status" class="notice">{{ notice }}</p>
    <fieldset v-if="info" :disabled="busy">
      <div class="box">
        <div class="line"><span>外部 Agent 地址</span><code>{{ endpoint }}/md</code>
          <button type="button" @click="copy(endpoint + '/md')">复制地址</button>
        </div>
        <div class="line"><span>当前模型</span><strong>{{ info.route.model }}</strong>
          <span>{{ local ? 'Ollama' : info.route.provider==='modelbest' ? '面壁' : '百炼' }} · {{ info.route.loopback ? '本机接口' : '远程接口' }}</span>
        </div>
        <p v-if="info.route.execution?.offline">完全离线 · 仅限已授权的本机工具。</p>
        <p v-else-if="info.route.execution?.strategy==='adaptive'">智能调度 · {{ info.route.execution.inference==='cloud' ? '确认后发送至 ' + info.route.execution.destination : info.route.execution.local_ready ? '本机推理' : '暂无可用推理服务' }}</p>
        <p v-else-if="info.route.execution?.mode === 'cloud'">纯云端 · 提问和文档摘录发送至 {{ info.route.execution.destination }}，工具结果外发需确认。</p>
        <p v-else-if="info.route.execution?.mode === 'local'">纯端 · 本机推理，已授权的公开搜索与网页读取每次需确认。</p>
        <p v-else-if="info.route.execution">云端＋本地 · {{ info.route.execution.review ? '复核需逐次确认，模型为 ' + info.route.execution.review.model : '未配置云端复核凭据' }}。联网工具可能产生费用。</p>
        <p v-if="!info.route.configured" class="warning">此模型还没有可用的凭据，请先在“连接与密钥”中配置。</p>
        <p>Studio 会把提问、所选摘录和历史发给当前模型。云端模型和联网工具可能将内容发送至云端并产生费用。问题、回答、来源标题和操作记录会保存在本机。</p>
        <div class="actions">
          <button type="button" class="primary" @click="save('pair')">{{ info.enabled ? '更换密钥' : '启用并生成密钥' }}</button>
          <button v-if="info.enabled" type="button" class="danger" @click="save('disable')">停用并撤销密钥</button>
        </div>
        <div v-if="token" class="secret">
          <label>新接入密钥 · 仅此次显示
            <input :value="token" :type="reveal ? 'text' : 'password'" readonly autocomplete="off" @focus="$event.target.select()" />
          </label>
          <div class="actions">
            <button type="button" @click="copy(token)">复制密钥</button>
            <button type="button" @click="reveal = !reveal">{{ reveal ? '隐藏' : '显示' }}</button>
            <button type="button" @click="forget">已保存，收起</button>
          </div>
          <p>请粘贴到 Studio 的外部 Agent 设置中。任何持有此密钥的本机程序都能调用已授权工具并提交审批决定，请勿分享。</p>
        </div>
        <details>
          <summary>兼容聊天接口</summary>
          <p>在自定义 Chat Completions 中使用同一个接入密钥。仅支持文本，无法显示审批卡片。正式接入请选择外部 Agent 模式。</p>
          <div class="line"><code>{{ endpoint }}</code><button type="button" @click="copy(endpoint)">复制基础地址</button></div>
          <p><code>castorice-chat</code> 只对话。纯端使用联网工具需通过支持审批的 Studio 接口，兼容对话接口不提供此审批。</p>
        </details>
      </div>
      <h4>允许 Studio 使用的工具</h4>
      <p>默认仅对话。Studio 每次只能请求已勾选的工具。纯端可直连 B 站、Bing 和公开网页。云端＋本地的常规联网和生成服务使用百炼。文件工具可读取已授权的文件夹，其他文件夹由 Studio 弹出审批。</p>
      <div class="tools">
        <label v-for="tool in info.catalog" :key="tool.name" :class="{ chosen: selected.includes(tool.name) }">
          <input type="checkbox" :checked="selected.includes(tool.name)" :disabled="unavailable(tool) && !selected.includes(tool.name)"
            @change="selected = toggleTool(info.catalog, selected, tool.name, $event.target.checked)" />
          <span>{{ tool.title }}</span>
          <small v-if="unavailable(tool)">{{ capabilityLabel(tool.reason, 'zh-CN') }}</small>
          <small v-else-if="tool.confirmation === 'target'">按目标授权</small>
          <small v-else-if="tool.public && info.route.execution?.public_search">公开访问 · 每次审批</small>
          <small v-else-if="tool.approval === 'always'">每次审批</small>
          <small v-else-if="tool.approval === 'once'">会话首次审批</small>
          <small v-else-if="tool.name.startsWith('web_') || !tool.local">云端</small>
        </label>
      </div>
      <template v-if="info.host_catalog?.length">
        <h4>跨软件协作 · 宿主能力</h4>
        <div class="line"><span>宿主协议 v1</span><code>{{ endpoint }}/host</code>
          <button type="button" @click="copy(endpoint + '/host')">复制地址</button>
        </div>
        <p>仅限本机模型。选择允许中枢请求配对应用执行的操作。对方也须声明支持，每次操作都需确认。旧版客户端不受影响。</p>
        <p>后台浏览器仅可搜索、读取。修改文档只生成预览，保存由宿主决定。共享同一密钥的客户端共用此授权范围。</p>
        <div class="tools">
          <label v-for="tool in info.host_catalog" :key="tool.name" :class="{ chosen: selected.includes(tool.name) }">
            <input type="checkbox" :checked="selected.includes(tool.name)" :disabled="unavailable(tool) && !selected.includes(tool.name)"
              @change="selected = toggleTool(info.host_catalog, selected, tool.name, $event.target.checked)" />
            <span>{{ tool.title }}</span>
            <small>{{ unavailable(tool) ? capabilityLabel(tool.reason, 'zh-CN') : '每次确认' }}</small>
          </label>
        </div>
      </template>
      <div v-if="info.enabled" class="actions">
        <button type="button" class="primary" :disabled="!dirty" @click="save('tools')">保存工具权限</button>
        <span>变更会停止正在执行的 Studio 请求，已提交的云端任务可能继续计费。</span>
      </div>
      <h4>最近调用</h4>
      <p v-if="!info.recent.length">暂无调用。点击刷新可更新记录。</p>
      <table v-else>
        <thead><tr><th>时间</th><th>模型</th><th>状态</th><th>估算费用</th></tr></thead>
        <tbody><tr v-for="(item, index) in info.recent" :key="index">
          <td>{{ new Date(item.created_at * 1000).toLocaleString() }}</td><td>{{ item.model }}</td>
          <td>{{ mdStatus[item.status] || item.status }}</td><td>{{ item.cost == null ? '—' : item.cost + ' ' + (item.currency || 'CNY') }}</td>
        </tr></tbody>
      </table>
    </fieldset>
  </section>
</template>

<script setup>
import { computed, watch, inject, onBeforeUnmount, onMounted, ref } from 'vue'
import { settingsRequest } from '../composables/useApplicationSettings.js'
import { createPairing, mdEndpoint, mdStatus, toggleTool } from '../utils/mdLink.js'
import { capabilityLabel } from '../utils/agentEvents.js'

const ask = inject('hubConfirm')
const emit = defineEmits(['dirty'])
const endpoint = mdEndpoint(location.port)
const info = ref(null), selected = ref([]), busy = ref(false), error = ref(''), notice = ref('')
const token = ref(''), reveal = ref(false)
const local = computed(() => info.value?.route.provider === 'ollama')
const unavailable = tool => tool.available === false
const dirty = computed(() => selected.value.slice().sort().join() !== info.value?.tools.slice().sort().join())
watch(() => !!info.value && dirty.value, value => emit('dirty', value))
const headers = { 'X-Castorice-Settings': '1', 'Content-Type': 'application/json' }

function forget() {
  token.value = ''
  reveal.value = false
}
async function update(action) {
  if (busy.value) return
  busy.value = true
  error.value = notice.value = ''
  try {
    const { data, key, message } = await action()
    if (key || !data.enabled || (!message && info.value?.revision !== data.revision)) forget()
    info.value = data
    selected.value = [...data.tools]
    if (key) token.value = key
    notice.value = message || ''
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}
async function load() {
  if (info.value && dirty.value && !(await ask({title: '刷新接入状态？', body: '将放弃未保存的工具权限。', ok: '刷新', cancel: '取消', danger: true }))) return
  return update(async () => ({ data: await settingsRequest('/md', { headers, cache: 'no-store' }) }))
}
async function save(mode) {
  if (info.value.enabled && mode !== 'tools' &&
      !(await ask({ title: '变更 Studio 接入？',
        body: '旧密钥将立即失效，正在执行的 Studio 请求会停止。已提交的云端任务可能继续计费。确定继续？',
        ok: '继续', cancel: '取消', danger: true }))) return
  return update(async () => {
    const pair = mode === 'pair' ? await createPairing() : null
    const body = { revision: info.value.revision, enabled: mode !== 'disable',
      tools: selected.value, verifier: pair?.verifier }
    const data = await settingsRequest('/md', { method: 'PUT', headers, body: JSON.stringify(body) })
    return { data, key: pair?.token, message: data.enabled ? '接入设置已保存' : '接入已停用，旧密钥已撤销' }
  })
}
async function copy(value) {
  error.value = notice.value = ''
  try {
    await navigator.clipboard.writeText(value)
    notice.value = '已复制到剪贴板'
  } catch {
    error.value = '无法访问剪贴板，请选中内容手动复制。'
  }
}
onMounted(load)
onBeforeUnmount(forget)
</script>

<style scoped>
.md-panel { --edge:var(--hub-line); overflow-wrap:anywhere; }
.heading,.line,.actions {display:flex; gap:10px; align-items:center; flex-wrap:wrap}
.heading h3 {margin:0; font-size:16px}
.heading button {margin-left:auto}
.badge {border-radius:12px; padding:2px 10px; background:rgba(190,176,255,.1); font-size:12px}
.badge.on {background:rgba(120,255,211,.14); color:var(--hub-good)}
.md-panel p,.actions span {color:var(--hub-muted); font-size:13px}
.box {background:var(--settings-subtle); padding:16px; border:1px solid var(--edge); border-radius:14px}
.line {margin-bottom:10px}
.line>span:first-child {min-width:112px; color:var(--hub-muted)}
.line code,.md-panel strong {color:var(--hub-text)}
.md-panel .danger,.md-panel .error {color:#ffbeca}
.md-panel .notice {color:#aee7d5}
.md-panel .warning {color:#ffdea1}
.md-panel details,.secret {margin-top:16px; border-top:1px solid var(--edge); padding-top:12px}
summary {cursor:pointer; color:var(--hub-accent)}
.secret input {width:100%; padding:9px; box-sizing:border-box; background:var(--settings-control); color:inherit; border:1px solid var(--edge); border-radius:8px; margin:8px 0}
.md-panel fieldset {margin:0; padding:0; border:0; min-width:0}
.tools {display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr)); gap:8px; margin:12px 0}
.tools label {display:flex; gap:6px; align-items:center; margin:0; padding:10px 8px; background:var(--settings-subtle); border:1px solid var(--edge); border-radius:10px; cursor:pointer}
.tools label.chosen {border-color:var(--hub-edge); background:rgba(150,133,243,.13)}
.tools input {accent-color:var(--hub-accent)}
.tools small {margin-left:auto; color:var(--hub-muted)}
.md-panel h4 {font-size:15px; margin:22px 0 6px}
table {border-collapse:collapse; width:100%; text-align:left; font-size:13px}
td,th {padding:7px 4px; border-bottom:1px solid var(--edge)}
</style>
