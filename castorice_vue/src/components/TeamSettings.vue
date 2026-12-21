<template>
  <section class="team-settings" :aria-busy="busy">
    <header><h3>Agent 团队</h3>
      <button type="button" :disabled="busy || !revision" @click="packInput.click()">批量更换头像</button>
      <input ref="packInput" hidden type="file" accept=".zip" @change="upload($event)" />
    </header>
    <p v-if="revision">{{ bundled ? '已内置七位成员的 GIF 头像，恢复默认即可使用原图。' : '精简版默认显示首字母，团队分工功能完整。' }} 可单独更换 GIF，每张不超过 24 MiB。</p>
    <p>已配对应用可读取团队显示名和头像。修改显示名不会更改角色分工或模型身份。</p>
    <p v-if="error" role="alert" class="warning">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <div class="roster">
      <article v-for="card in cards" :key="card.id" class="module-card">
        <div class="portrait">
          <img v-if="card.avatar" :src="portrait(card)" alt="" loading="lazy" />
          <strong v-else>{{ card.display_name.slice(0, 1) }}</strong>
        </div>
        <div>
          <small>{{ card.role === 'leader' ? '主 Agent' : '子 Agent' }} · {{ card.name }}</small>
          <input v-model="names[card.id]" :disabled="busy" maxlength="32" :aria-label="card.name+' 显示名'" />
          <div class="actions">
            <button type="button" :disabled="busy" @click="choose(card.id)">更换 GIF</button>
            <button v-if="card.avatar" type="button" :disabled="busy" @click="reset(card)">恢复默认头像</button>
          </div>
        </div>
      </article>
    </div>
    <input ref="gifInput" hidden type="file" accept="image/gif" @change="upload($event, selected)" />
    <div class="actions">
      <button type="button" :disabled="busy" @click="load">重新载入</button>
      <button type="button" :disabled="busy || !revision" @click="restore">还原显示名</button>
      <button type="button" class="primary" :disabled="busy || !revision" @click="save">保存显示名</button>
    </div>
  </section>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { settingsRequest } from '../composables/useApplicationSettings.js'
import { capabilities } from '../composables/useAgentCapabilities.js'
import { portrait } from '../utils/teamProfiles.js'

const cards = ref([]), names = ref({}), revision = ref(''), busy = ref(false)
const bundled = ref(false)
const error = ref(''), notice = ref(''), packInput = ref(), gifInput = ref(), selected = ref('')
const headers = { 'X-Castorice-Settings': '1' }

async function request(path, options, message = '', keepNames = false) {
  if (busy.value) return
  busy.value = true
  error.value = notice.value = ''
  try {
    const team = await settingsRequest('/team' + path, { cache:'no-store', ...options,
      headers:{...headers, ...options.headers} })
    revision.value = team.revision
    bundled.value = team.bundled_avatars
    cards.value = team.cards
    if (!keepNames) names.value = Object.fromEntries(team.cards.map(c => [c.id, c.display_name]))
    if (capabilities.data) capabilities.data.team_profiles = team
    notice.value = message
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}
function load() { return request('', {}) }
function restore() { names.value = Object.fromEntries(cards.value.map(c => [c.id, c.name])) }
function save() {
  return request('', {method:'PUT', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({revision:revision.value,names:names.value})}, '已保存团队显示名')
}
function choose(id) {
  selected.value = id
  gifInput.value.click()
}
function reset(card) {
  if (confirm('恢复 ' + card.display_name + ' 的默认头像？')) {
    return request('/avatars/' + card.id + '?revision=' + revision.value, {method:'DELETE'}, '已恢复默认头像', true)
  }
}
function upload(event, id) {
  const file = event.target.files[0]
  event.target.value = ''
  if (!file) return
  if (file.size > (id ? 24 : 128) * 1024 * 1024) { error.value = '文件超过大小限制'; return }
  if (!id && !confirm('用此资源包替换当前团队全部头像？显示名将保留。')) return
  const path = id ? '/avatars/' + id : '/pack'
  return request(path + '?revision=' + revision.value, {method:'POST',body:file},
    id ? '头像已更新' : '团队头像包已导入', true)
}
onMounted(load)
</script>

<style scoped>
header,.actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
header { justify-content:space-between; }
.roster { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(280px,100%),1fr)); gap:12px; margin:16px 0; }
article { display:grid; grid-template-columns:56px minmax(0,1fr); align-items:center; gap:12px; margin:0; }
.portrait { display:grid; place-items:center; width:56px; height:56px; border-radius:50%; overflow:hidden; background:#9373da45; font-size:22px; }
.portrait img { width:100%; height:100%; object-fit:cover; }
input:not([hidden]) { display:block; box-sizing:border-box; width:100%; margin:6px 0 10px; }
input[hidden] { display:none; }
.warning { color:#ffbea8; }
</style>
