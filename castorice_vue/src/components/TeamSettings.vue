<template>
  <section class="team-settings" :aria-busy="busy">
    <header>
      <h3>成员资料<span v-if="cards.length"> · {{ cards.length }}</span></h3>
      <button type="button" :disabled="busy || !revision" @click="packInput.click()">
        <HubIcon name="image" :size="15" />批量更换头像
      </button>
      <input ref="packInput" hidden type="file" accept=".zip" @change="upload($event)" />
    </header>
    <p>已配对应用可读取团队显示名和头像。修改显示名不会更改角色分工或模型身份。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <p v-if="busy && !revision" role="status">正在载入团队…</p>
    <div class="roster">
      <article v-for="card in cards" :key="card.id" class="member" :class="{leader:card.role==='leader'}">
        <button type="button" class="portrait" :aria-label="'更换 ' + card.display_name + ' 的头像'"
                title="更换 GIF 头像" :disabled="busy" @click="choose(card.id)">
          <img v-if="portrait(card) && !broken[portrait(card)]" :src="portrait(card)" alt="" loading="lazy" @error="broken[portrait(card)] = true" />
          <strong v-else>{{ card.display_name.slice(0, 1) }}</strong>
          <span><HubIcon name="image" :size="19" /></span>
        </button>
        <div class="member-body">
          <label>
            <small>{{ card.role === 'leader' ? '主 Agent' : '子 Agent' }} · {{ card.name }}</small>
            <input v-model="names[card.id]" :disabled="busy" maxlength="32" :aria-label="card.name+' 显示名'" />
          </label>
          <div class="member-actions">
            <button type="button" :disabled="busy" @click="choose(card.id)">更换 GIF</button>
            <button v-if="card.avatar" type="button" :disabled="busy" @click="reset(card)">恢复默认头像</button>
          </div>
        </div>
      </article>
    </div>
    <p v-if="revision">{{ bundled ? '已内置七位成员的 GIF 头像，可随时恢复默认。' : '精简版默认显示首字母，团队分工功能完整。' }} 单张 GIF 不超过 24 MiB，批量上传限 128 MiB 的 ZIP 包。</p>
    <input ref="gifInput" hidden type="file" accept="image/gif" @change="upload($event, selected)" />
    <div class="actions">
      <button type="button" :disabled="busy" @click="load">重新载入</button>
      <button type="button" :disabled="busy || !revision" @click="restore">还原显示名</button>
      <button type="button" class="primary" :disabled="busy || !revision" @click="save">保存显示名</button>
    </div>
  </section>
</template>

<script setup>
import { computed, inject, onMounted, ref, watch } from 'vue'
import HubIcon from './HubIcon.vue'
import { settingsRequest } from '../composables/useApplicationSettings.js'
import { capabilities } from '../composables/useAgentCapabilities.js'
import { portrait } from '../utils/teamProfiles.js'

const cards = ref([]), names = ref({}), revision = ref(''), busy = ref(false)
const bundled = ref(false)
const error = ref(''), notice = ref(''), packInput = ref(), gifInput = ref(), selected = ref('')
const headers = { 'X-Castorice-Settings': '1' }
const ask = inject('hubConfirm')
const emit = defineEmits(['dirty'])
const broken = ref({})
const changed = computed(() => cards.value.some(c => names.value[c.id] !== c.display_name))
watch(changed, value => emit('dirty', value))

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
async function load() {
  if (changed.value && !(await ask({ title: '重新载入团队？', body: '尚未保存的显示名更改将丢失。', ok: '重新载入', cancel: '取消', danger: true }))) return
  return request('', {})
}
function restore() { names.value = Object.fromEntries(cards.value.map(c => [c.id, c.name])) }
function save() {
  return request('', {method:'PUT', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({revision:revision.value,names:names.value})}, '已保存团队显示名')
}
function choose(id) {
  selected.value = id
  gifInput.value.click()
}
async function reset(card) {
  if (await ask({ title: '恢复默认头像？', body: '将替换 ' + card.display_name + ' 当前的头像。', ok: '恢复默认', cancel: '取消', danger: true })) {
    return request('/avatars/' + card.id + '?revision=' + revision.value, {method:'DELETE'}, '已恢复默认头像', true)
  }
}
async function upload(event, id) {
  const file = event.target.files[0]
  event.target.value = ''
  if (!file) return
  if (file.size > (id ? 24 : 128) * 1024 * 1024) { error.value = '文件超过大小限制'; return }
  if (!id && !(await ask({ title: '替换团队头像？', body: '将用此资源包替换当前团队全部头像，显示名将保留。', ok: '替换头像', cancel: '取消', danger: true }))) return
  const path = id ? '/avatars/' + id : '/pack'
  return request(path + '?revision=' + revision.value, {method:'POST',body:file},
    id ? '头像已更新' : '团队头像包已导入', true)
}
onMounted(load)
</script>

<style scoped>
header, .actions, .member-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
header { justify-content: space-between; }
.actions { justify-content: flex-end; padding-top: 12px; }
.actions .primary { margin-left: auto; }
.roster { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(312px,100%),1fr)); gap: 12px; margin: 16px 0; }
.member {
  display: grid;
  grid-template-columns: 70px minmax(0,1fr);
  align-items: center;
  gap: 16px;
  border-radius: 16px;
  border: 1px solid var(--hub-line);
  background: var(--settings-subtle);
  padding: 14px 16px;
}
.member.leader {
  grid-column: 1 / -1;
  background: linear-gradient(110deg,rgba(166,132,255,.14),rgba(107,151,227,.05));
  border-color: rgba(190,167,255,.32);
}
.member.leader small { color: var(--hub-accent); }
.member .portrait {
  position: relative;
  display: grid;
  place-items: center;
  padding: 0;
  width: 70px;
  height: 70px;
  border-radius: 50%;
  background: rgba(175,154,253,.14);
  font-size: 24px;
  overflow: hidden;
}
.portrait img { display: block; width: 100%; height: 100%; object-fit: cover; }
.portrait span {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  background: #090f248f;
  opacity: 0;
  transition: opacity .2s;
}
.portrait:is(:hover,:focus-visible) span { opacity: 1; }
.member-body label { margin: 0; min-width: 0; }
.member-body .member-actions button { padding: 3px 0; border: 0; min-height: 26px; color: var(--hub-accent); background: transparent; }
.member-body .member-actions button + button { margin-left: 6px; color: var(--hub-muted); }
.member-body .member-actions button:hover { text-decoration: underline; text-underline-offset: 3px; }
input[hidden] { display: none; }
@container settingsBody (min-width: 540px) {
  .leader .member-body { display: flex; gap: 20px; align-items: center; }
  .leader .member-body label { flex: 1; max-width: 310px; }
}
@container settingsBody (width < 338px) {
  .member { gap: 10px; grid-template-columns: 48px 1fr; padding: 12px; }
  .member .portrait { width: 48px; height: 48px; }
}
</style>
