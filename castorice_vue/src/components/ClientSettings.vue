<template>
  <section class="clients">
    <header>
      <h3><HubIcon name="shield" :size="18" />本机中枢<span v-if="state.hub_id"> · {{ state.hub_id.slice(0, 8) }}</span></h3>
      <button type="button" :disabled="busy" @click="refresh"><HubIcon name="refresh" :size="15" />刷新</button>
    </header>
    <p v-if="model">{{ model }}</p>
    <p>从这台电脑上的应用发起连接，核对两边的六位短码。名称由对方提供，只批准你刚发起的请求。</p>
    <p v-if="loading" role="status">正在检查接入状态…</p>
    <p v-if="error" class="warning" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <h4 v-if="reviews.length">待确认操作 · {{ reviews.length }}</h4>
    <ApprovalGroup>
      <article v-for="r in reviews" :key="r.approval_id" class="module-card">
        <header><strong>{{ clientLabel(r.client_id) }} · {{ r.pairing_id.slice(0, 8) }}</strong>
          <span>{{ r.tool === 'cloud_inference' ? '确认本轮云端推理' : r.tool === 'cloud_export' ? '确认向云端发送结果' : catalog.find(t => t.name === r.tool)?.title || r.tool }}</span></header>
        <p>请求 {{ r.request_id }} · {{ r.tool }}</p>
        <p v-if="r.tool === 'run_host_code'" class="warning">代码将在本机以当前用户权限运行，可读写文件和访问网络。请检查全部代码。</p>
        <pre dir="ltr">{{ r.summary }}</pre>
        <label v-for="(target, index) in r.targets" :key="index">
          <input type="radio" v-model="targets[r.approval_id]" :name="r.approval_id" :value="index" /> {{ target }}
        </label>
        <p v-if="r.native_only">请在请求方窗口上的系统弹窗中确认。此操作只对所选程序生效。</p>
        <div v-else class="actions">
          <button type="button" :disabled="busy" @click="decide(r, false)">{{ r.tool === 'cloud_export' ? '仅留本机' : '拒绝操作' }}</button>
          <button type="button" class="primary" :disabled="busy || (!!r.targets.length && targets[r.approval_id] == null)"
            @click="decide(r, true)">{{ r.tool === 'cloud_export' ? '仅发送本次结果' : '仅允许本次' }}</button>
        </div>
      </article>
    </ApprovalGroup>
    <h4 v-if="suggestions.length">待处理权限提示</h4>
    <ApprovalGroup>
      <article v-for="s in suggestions" :key="'access-' + s.app.pairing_id" class="module-card">
        <strong>{{ clientLabel(s.app.client_id) }} · {{ s.app.pairing_id.slice(0,8) }}</strong>
        <p>上次请求缺少{{ s.names }}。本轮未执行，授权后请重新发送。</p>
        <p v-if="!s.ready" class="warning">当前模式无法授权全部所需工具，请检查模型或离线设置。</p>
        <div class="actions">
          <button type="button" :disabled="busy" @click="dismiss(s.app)">忽略</button>
          <button type="button" class="primary" :disabled="busy || !s.ready" @click="stage(s)">选中所需权限</button>
        </div>
      </article>
    </ApprovalGroup>
    <h4 class="settings-divider">待配对 · {{ state.pending.length }}</h4>
    <p v-if="!state.pending.length && !loading && !error">正在等待连接请求，应用发起配对后，短码会出现在这里。</p>
    <ApprovalGroup>
      <article v-for="p in state.pending" :key="p.pairing_id" class="module-card">
        <header><strong>{{ clientLabel(p.client_id) }}</strong><span>剩余 {{ p.expires_in }} 秒</span></header>
        <output>{{ p.code.slice(0, 3) }} {{ p.code.slice(3) }}</output>
        <p>允许使用中枢模型进行对话。调用可能产生模型费用。按需勾选额外权限，具体操作仍受审批策略限制。</p>
        <AccessPresets :catalog="available(p)" :profiles="profiles" :selected="chosen(p)" :busy="busy" pending
          @add="add(p, $event)" @clear="set(p, [])" @auto="automatic(p, $event)" />
        <div class="permissions">
          <label v-for="tool in available(p).filter(t => !t.policy)" :key="tool.name">
            <input type="checkbox" :disabled="busy || !(tool.assignable ?? tool.available)" :checked="chosen(p).includes(tool.name)"
              @change="toggle(p, tool, $event)" />
            {{ tool.title }}<small>{{ hint(tool) }}</small>
          </label>
        </div>
        <div class="actions">
          <button type="button" :disabled="busy" @click="review(p, false)">拒绝</button>
          <button type="button" class="primary" :disabled="busy || !p.expires_in" @click="review(p, true)">
            {{ chosen(p).length ? '短码一致，允许配对' : '短码一致，仅允许对话' }}
          </button>
        </div>
      </article>
    </ApprovalGroup>
    <h4 class="settings-divider">已配对应用 · {{ state.clients.length }}</h4>
    <p v-if="!state.clients.length && !loading && !error">暂无已配对应用。</p>
    <article v-for="p in state.clients" :key="p.pairing_id" class="module-card linked">
      <header><strong><HubIcon name="apps" :size="17" />{{ clientLabel(p.client_id) }}</strong><span class="scope">{{ summary(p) }}</span></header>
      <small v-if="p.instances" class="online">已连接 · {{ p.instances }} 个应用实例正在保持中枢运行</small>
      <p>{{ new Date(p.created_at * 1000).toLocaleString() }} 配对 · {{ p.pairing_id.slice(0, 8) }}</p>
      <p v-if="p.last_request">最近调用 {{ new Date(p.last_request * 1000).toLocaleString() }} · 累计 {{ p.requests }} 次</p>
      <div v-for="item in launches.filter(x => x.pairing_id === p.pairing_id)" :key="item.id" class="launch-rule">
        <div><strong>始终允许启动 · {{ item.name }}</strong><small dir="ltr">{{ item.path }}</small></div>
        <button type="button" :disabled="busy" @click="forget(p, item)">取消始终允许</button>
      </div>
      <details :ref="el => register(p, el)">
        <summary>管理权限</summary>
        <AccessPresets :catalog="catalog" :profiles="profiles" :selected="chosen(p)" :busy="busy"
          @add="add(p, $event)" @clear="set(p, [])" @auto="automatic(p, $event)" />
        <p v-if="drafts[p.pairing_id]" role="status">待保存 · {{ describe(p) }}</p>
        <div class="permissions">
          <label v-for="t in catalog.filter(t => !t.policy)" :key="t.name">
            <input type="checkbox" :disabled="busy || (!(t.assignable ?? t.available) && !chosen(p).includes(t.name))"
              :checked="chosen(p).includes(t.name)" @change="toggle(p, t, $event)" />
            {{ t.title }}<small>{{ hint(t) }}</small>
          </label>
        </div>
        <p v-if="stale(p).length" class="warning">保存时会移除已失效的权限 · {{ stale(p).join('、') }}</p>
        <p>更改权限会停止此应用正在执行的请求，并清除它已记住的启动授权。</p>
        <button type="button" class="primary" :disabled="busy || (!drafts[p.pairing_id] && !stale(p).length)" @click="update(p)">保存权限</button>
      </details>
      <div class="actions"><button type="button" class="danger" :disabled="busy" @click="revoke(p)">撤销配对</button></div>
    </article>
  </section>
</template>

<script setup>
import ApprovalGroup from './ApprovalGroup.vue'
import { computed, inject, watch, onBeforeUnmount, onMounted, ref } from 'vue'
import { settingsRequest } from '../composables/useApplicationSettings.js'
import { clientLabel, toggleTool } from '../utils/mdLink.js'
import AccessPresets from './AccessPresets.vue'
import { addPermissions, commonNames, commonPolicy, grantable } from '../utils/accessProfiles.js'

import HubIcon from './HubIcon.vue'
const ask = inject('hubConfirm')
const emit = defineEmits(['dirty'])
const loading = ref(true)
const profiles = ref([]), pendingAccess = ref([]), launches = ref([])
const details = new Map()
const register = (p, element) => element ? details.set(p.pairing_id, element) : details.delete(p.pairing_id)
const state = ref({ pending: [], clients: [] })
const reviews = ref([]), targets = ref({})
const hint = tool => (tool.host ? ' · 由应用执行' : tool.review_at === 'hub' ? ' · 中枢逐次确认' : '') +
  (tool.available ? '' : tool.assignable ? ' · 待安装或启用' : ' · 当前不可用')
const stale = p => chosen(p).filter(name => !catalog.value.some(t => t.name === name))
const catalog = ref([]), drafts = ref({}), busy = ref(false), error = ref(''), notice = ref(''), model = ref('')
const headers = { 'X-Castorice-Settings': '1', 'Content-Type': 'application/json' }
watch(() => Object.keys(drafts.value).length > 0, value => emit('dirty', value))
const chosen = p => drafts.value[p.pairing_id] ?? (p.code ? [] : p.tools)
const available = p => catalog.value.filter(t => p.tools.includes(t.name))
let timer, generation = 0, closed = false
function summary(p) {
  const count = p.tools.filter(n => n !== commonPolicy).length
  return count ? count + ' 项工具权限' + (p.tools.includes(commonPolicy) ? ' · 常用自动选择' : '') : '仅对话'
}
const title = n => catalog.value.find(t => t.name === n)?.title || n
const describe = p => chosen(p).map(title).join('、') || '仅对话'
const suggestions = computed(() => pendingAccess.value.flatMap(row => {
  const app = state.value.clients.find(p => p.pairing_id === row.pairing_id && p.revision === row.revision)
  if (!app) return []
  const tools = grantable(catalog.value, row.tools, row.tools)
  return [{ app, names: row.tools.map(title).join('、'), tools, ready: tools.length === row.tools.length }]
}))
function set(p, names) {
  if (names.length > 32) { error.value = '最多选择 32 项权限。'; return }
  drafts.value[p.pairing_id] = names.some(n => commonNames.includes(n)) ? names : names.filter(n => n !== commonPolicy)
}
function add(p, tools) {
  try { set(p, addPermissions(chosen(p), tools)) } catch (e) { error.value = e.message }
}
function automatic(p, yes) {
  set(p, toggleTool(catalog.value, chosen(p), commonPolicy, yes))
}
function stage(s) {
  add(s.app, s.tools)
  const el = details.get(s.app.pairing_id)
  if (el) { el.open = true; el.scrollIntoView({ block: 'nearest' }) }
}
async function forget(p, item) {
  if (busy.value || !(await ask({title: '取消长期授权？', body: '取消对「' + item.name + '」的长期授权后，下次启动需要重新确认。', ok: '取消授权', cancel: '返回', danger: true }))) return
  busy.value = true
  error.value = notice.value = ''
  try {
    const url = '/clients/' + encodeURIComponent(p.pairing_id) + '/launches/' + encodeURIComponent(item.id) + '/revoke'
    await settingsRequest(url, { method: 'POST', headers })
    notice.value = '已取消「' + item.name + '」的长期启动授权'
  } catch (e) { error.value = e.message }
  finally { busy.value = false; await refresh() }
}
async function dismiss(p) {
  try {
    await settingsRequest('/clients/' + encodeURIComponent(p.pairing_id) + '/dismiss', { method: 'POST', headers })
    await refresh()
  } catch (e) { error.value = e.message }
}
function toggle(p, tool, event) {
  set(p, toggleTool(catalog.value, chosen(p), tool.name, event.target.checked))
}
async function refresh() {
  const stamp = ++generation
  clearTimeout(timer)
  try {
    const [result, pending, permissions] = await Promise.all(['', '/reviews', '/catalog'].map(
      path => settingsRequest('/clients' + path, { headers, cache: 'no-store' })))
    if (stamp !== generation || closed) return
    catalog.value = permissions.tools
    profiles.value = permissions.profiles || []
    pendingAccess.value = pending.suggestions || []
    launches.value = pending.remembered_apps || []
    model.value = permissions.model
    reviews.value = pending.reviews
    for (const id of Object.keys(targets.value)) {
      if (!reviews.value.some(r => r.approval_id === id)) delete targets.value[id]
    }
    for (const id of Object.keys(drafts.value)) {
      const old = state.value.clients.find(p => p.pairing_id === id)
      const now = result.clients.find(p => p.pairing_id === id)
      if (!result.pending.some(p => p.pairing_id === id) && (!old || !now || old.revision !== now.revision)) delete drafts.value[id]
    }
    state.value = result
  } catch (e) {
    if (stamp === generation) error.value = e.message
  } finally {
    if (!closed && stamp === generation) loading.value = false
    if (!closed && stamp === generation) timer = setTimeout(refresh, 2500)
  }
}
async function send(p, suffix, payload, done) {
  if (busy.value) return
  clearTimeout(timer)
  generation++
  busy.value = true
  error.value = notice.value = ''
  try {
    await settingsRequest('/clients/' + encodeURIComponent(p.pairing_id) + suffix, {
      headers, method: suffix ? 'POST' : 'PUT', body: JSON.stringify(payload),
    })
    delete drafts.value[p.pairing_id]
    notice.value = done
  } catch (e) { error.value = e.message + '，请刷新并检查请求是否已过期。' }
  finally { busy.value = false; await refresh() }
}
async function decide(r, approved) {
  if (busy.value) return
  clearTimeout(timer)
  generation++
  busy.value = true
  error.value = notice.value = ''
  try {
    const target_index = approved && r.targets.length ? targets.value[r.approval_id] : undefined
    await settingsRequest('/clients/reviews/' + encodeURIComponent(r.request_id) + '/' + encodeURIComponent(r.approval_id),
      { headers, method: 'POST', body: JSON.stringify({ approved, target_index }) })
    notice.value = approved ? '已允许本次操作，等待执行结果' : '已拒绝本次操作'
    reviews.value = reviews.value.filter(item => item.approval_id !== r.approval_id)
  } catch (e) { error.value = e.message + '，请检查请求是否已过期。' }
  finally { busy.value = false; await refresh() }
}
function review(p, approve) {
  return send(p, '/review', { code: p.code, approve, tools: approve ? chosen(p) : [] },
    approve ? '已配对 · ' + clientLabel(p.client_id) : '已拒绝配对')
}
function update(p) {
  const tools = chosen(p).filter(name => !stale(p).includes(name))
  return send(p, '', { revision: p.revision, tools }, '已更新 · ' + clientLabel(p.client_id))
}
async function revoke(p) {
  if (await ask({
    title: '撤销配对？', body: '撤销 ' + clientLabel(p.client_id) + ' 的配对并停止它正在执行的请求。其他应用不受影响。',
    ok: '撤销配对', cancel: '返回', danger: true,
  })) {
    return send(p, '/revoke', { revision: p.revision }, '已撤销 · ' + clientLabel(p.client_id))
  }
}
onMounted(refresh)
onBeforeUnmount(() => { closed = true; generation++; clearTimeout(timer) })
</script>

<style scoped>
.clients { overflow-wrap: anywhere; }
header, .actions, .launch-rule { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
header h3, header strong { display: inline-flex; align-items: center; gap: 8px; }
header span, small { color: var(--hub-muted); font-size: 13px; }
.clients header h3 span { font-weight: 400; }
.clients .online { display: block; color: var(--hub-good); margin-top: 7px; }
.scope { padding: 3px 9px; border-radius: 12px; background: #a396ff17; color: var(--hub-accent); }
.actions { justify-content: flex-end; margin-top: 12px; }
.linked .actions { margin-top: 6px; }
output {
  display: block;
  width: fit-content;
  max-width: 100%;
  font: bold 27px/1.4 Consolas, monospace;
  letter-spacing: .12em;
  text-align: center;
  margin: 14px auto;
  color: var(--hub-text);
  background: var(--settings-control);
  border: 1px solid var(--hub-edge);
  border-radius: 13px;
  padding: 5px 12px;
}
.linked details { border-top: 1px solid var(--hub-line); margin-top: 12px; }
.permissions { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%,217px), 1fr)); gap: 8px; margin: 14px 0; }
.permissions label {
  display: grid;
  grid-template-columns: 18px minmax(0, 1fr);
  align-content: center;
  align-items: center;
  gap: 0 8px;
  margin: 0;
  padding: 9px 11px;
  border-radius: 10px;
  border: 1px solid var(--hub-line);
  background: rgba(11,16,39,.14);
  font-size: 13px;
  cursor: pointer;
}
.permissions label:has(input:checked) { background: #aa9bff17; border-color: var(--hub-edge); }
.permissions label:has(input:disabled) { color: var(--hub-muted); cursor: default; }
.permissions small { grid-column: 2; font-size: 12px; }
.permissions small:empty { display: none; }
.launch-rule { padding: 10px 0; }
.launch-rule div { min-width: 0; flex: 1 1 220px; }
.launch-rule small { display: block; margin-top: 4px; overflow-wrap: anywhere; }
.clients .warning { color: var(--hub-warn); }
</style>
