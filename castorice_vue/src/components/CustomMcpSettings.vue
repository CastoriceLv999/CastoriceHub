<template>
  <section class="custom">
    <header>
      <h4>自定义本机服务 · {{ modelValue.length }} / 8</h4>
      <button type="button" :disabled="offline || editing || modelValue.length >= 8" @click="edit()">添加服务</button>
    </header>
    <p>管理托管工具授权，或添加已启动的 Streamable HTTP 服务。仅通过 /mcp 命令调用，不参与智能选择。第三方程序可能联网或修改文件，请只接入可信服务。</p>
    <article v-for="service in modelValue" :key="service.id" class="module-card">
      <header>
        <strong>/mcp {{ service.id }}</strong>
        <label><input type="checkbox" :disabled="editing" :checked="service.enabled"
          @change="update({ ...service, enabled: $event.target.checked })" />启用</label>
      </header>
      <p>{{ service.url.startsWith('managed:') ? '托管服务 · 按需启动' : service.url }}</p>
      <p>已选 {{ service.tools.length }} 项 · {{ service.tools.map(t => t.name).join('、') }}</p>
      <div class="actions">
        <button type="button" :disabled="editing || offline" @click="edit(service)">管理工具</button>
        <button type="button" :disabled="editing" @click="remove(service.id)">移除</button>
      </div>
    </article>
    <article v-if="editing" ref="form" class="module-card">
      <label>服务名 · 以小写字母开头，可用数字和短横线，最多 16 个字符
        <input v-model.trim="id" :disabled="!!original || busy" placeholder="math" maxlength="16" />
      </label>
      <p v-if="url.startsWith('managed:')">托管工具 · {{ url.slice(8) }} · 调用完成后自动关闭</p>
      <label v-else>本机服务地址
        <input v-model.trim="url" :disabled="busy" placeholder="http://127.0.0.1:9000/mcp" @input="resetDiscovery" />
      </label>
      <p>发现工具仅连接服务并读取清单，不执行工具。服务说明仅供你查看，模型只接收工具名、参数结构和你填写的用途。</p>
      <button type="button" :disabled="offline || busy || !url" @click="discover">
        {{ busy ? '正在连接…' : '测试连接并发现工具' }}
      </button>
      <p v-if="feedback" role="status">{{ feedback }}</p>
      <p v-if="methods.length">勾选允许调用的工具，最多 12 项。说明或参数有变化的工具需要重新勾选。</p>
      <div v-for="(item, index) in methods" :key="index" class="method">
        <label>
          <input v-model="item.checked" type="checkbox" :disabled="!item.schema || busy || (!item.checked && selected.length >= 12)" />
          <strong>{{ item.name }}</strong>
        </label>
        <p v-if="item.description">{{ item.description }}</p>
        <small v-if="!item.schema">暂不支持该工具的名称或参数结构</small>
        <template v-else>
          <details><summary>参数结构</summary><pre>{{ JSON.stringify(item.schema, null, 2) }}</pre></details>
          <input v-if="item.checked" v-model.trim="item.hint" :aria-label="item.name + ' 的用途'"
            placeholder="可选，向模型说明此工具的用途" maxlength="120" />
        </template>
      </div>
      <p v-if="error" role="alert">{{ error }}</p>
      <div class="actions">
        <button type="button" :disabled="busy || offline || !selected.length" @click="apply">应用选择 · {{ selected.length }}</button>
        <button type="button" @click="cancel">取消</button>
      </div>
    </article>
    <p v-if="editing || modelValue.length">先应用选择，再点击底部「保存设置」。已启用服务可在 Agent 输入框键入 /mcp 查看。</p>
  </section>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { settingsRequest } from '../composables/useApplicationSettings.js'
const props = defineProps({ modelValue: Array, offline: Boolean })
const emit = defineEmits(['update:modelValue', 'editing'])
const editing = ref(false), original = ref(null), busy = ref(false)
const id = ref(''), url = ref(''), methods = ref([]), feedback = ref(''), error = ref('')
const selected = computed(() => methods.value.filter(item => item.schema && item.checked))
const form = ref(null)
function selectPackage(item) {
  const address = 'managed:' + item.id
  edit(props.modelValue.find(service => service.url === address))
  url.value = address
  if (!original.value) id.value = item.id
  nextTick(() => form.value?.scrollIntoView({ block: 'nearest' }))
  discover()
}
defineExpose({ selectPackage })
let controller = null
function update(profile) {
  const list = props.modelValue.slice()
  const index = list.findIndex(item => item.id === profile.id)
  if (index < 0) list.push(profile)
  else list[index] = profile
  emit('update:modelValue', list)
}
function remove(key) {
  emit('update:modelValue', props.modelValue.filter(item => item.id !== key))
}
function resetDiscovery() {
  methods.value = []
  feedback.value = error.value = ''
}
function edit(service = null) {
  editing.value = true
  original.value = service
  id.value = service?.id || ''
  url.value = service?.url || ''
  resetDiscovery()
  methods.value = (service?.tools || []).map(item => ({ ...item, checked: true }))
}
function cancel() {
  controller?.abort()
  controller = null
  busy.value = editing.value = false
  resetDiscovery()
}
watch(() => props.offline, value => { if (value) cancel() })
watch(editing, value => emit('editing', value))
onBeforeUnmount(() => { controller?.abort(); emit('editing', false) })
async function discover() {
  const attempt = controller = new AbortController()
  busy.value = true
  const before = methods.value
  resetDiscovery()
  try {
    const data = await settingsRequest('/mcp/discover', {
      method: 'POST', signal: attempt.signal, headers: { 'Content-Type': 'application/json', 'X-Castorice-Settings': '1' },
      body: JSON.stringify({ url: url.value }),
    })
    if (controller !== attempt) return
    url.value = data.url
    methods.value = data.tools.map(item => {
      const saved = before.find(t => t.name === item.name && t.signature === item.signature)
      return { ...item, checked: !!saved?.checked, hint: saved?.hint || '' }
    })
    feedback.value = '连接成功 · 发现 ' + data.tools.length + ' 项，可选 ' + data.tools.filter(t => t.schema).length + ' 项'
  } catch (e) {
    if (controller === attempt) error.value = e.message
  } finally {
    if (controller === attempt) busy.value = false
  }
}
function apply() {
  if (!/^[a-z][a-z0-9-]{0,15}$/.test(id.value)) { error.value = '请检查服务名格式。'; return }
  if (!original.value && props.modelValue.some(item => item.id === id.value)) { error.value = '服务名已存在。'; return }
  update({ id: id.value, url: url.value, enabled: original.value?.enabled ?? true,
    tools: selected.value.map(({ name, schema, hint, signature }) => ({ name, schema, hint, signature })) })
  cancel()
}
</script>

<style scoped>
.custom { overflow-wrap: anywhere; }
header, .actions { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
.actions { justify-content: flex-end; margin-top: 12px; }
label { display: block; margin: 8px 0; }
input:not([type="checkbox"]) { display: block; width: 100%; box-sizing: border-box; margin-top: 6px; }
input[type="checkbox"] { width: auto; margin-right: 6px; }
.method { border-top: 1px solid var(--hub-line); margin-top: 12px; }
summary { cursor: pointer; font-size: 13px; }
pre { overflow: auto; max-height: 180px; }
small, [role="alert"] { color: var(--hub-warn); }
</style>
