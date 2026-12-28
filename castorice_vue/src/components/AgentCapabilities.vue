<template>
  <details class="inventory">
    <summary><HubIcon name="tool" :size="15" /> {{ zh ? '当前能力' : 'Current capabilities' }} <span v-if="data">{{ enabled }} / {{ data.tools.length }}</span></summary>
    <div class="bar">
      <span>{{ zh ? '按当前模式与本机配置' : 'Current mode and setup' }}</span>
      <button type="button" :disabled="capabilities.loading" @click="refreshCapabilities(lang)">
        {{ capabilities.loading ? (zh ? '检查中…' : 'Checking…') : (zh ? '重新检查' : 'Recheck') }}
      </button>
    </div>
    <p v-if="capabilities.error" role="alert">{{ zh ? '无法读取能力清单，请检查后台服务。' : 'Cannot load capabilities. Check the backend.' }}</p>
    <template v-if="data">
      <section v-if="data.languages.length">
        <h4>{{ zh ? '本机编程语言' : 'Host languages' }}</h4>
        <p v-if="installed.length">{{ installed.join(' · ') }}</p>
        <p v-if="missing.length" class="muted">{{ zh ? '未检测到' : 'Not detected' }} · {{ missing.join(' · ') }}</p>
      </section>
      <label class="capability-filter">
        <HubIcon name="search" :size="15" />
        <input v-model.trim="filter" type="search" :placeholder="zh ? '查找工具' : 'Search tools'" :aria-label="zh ? '查找工具' : 'Search tools'" />
      </label>
      <p v-if="!filtered.length">{{ zh ? '没有匹配的工具' : 'No matching tools' }}</p>
      <ul>
        <li v-for="tool in filtered" :key="tool.name">
          <div>{{ tool.title }}
            <small v-if="tool.needs_document">{{ zh ? '需文档' : 'Document required' }}</small>
            <small v-if="tool.needs_image">{{ zh ? '需图片' : 'Image required' }}</small>
            <small v-if="tool.requires_window">{{ zh ? '需打开 VS Code' : 'Open VS Code first' }}</small>
          </div>
          <span :class="tool.state">{{ capabilityLabel(tool.reason || (tool.confirmation === 'none' ? tool.state : tool.confirmation), lang) }}</span>
        </li>
      </ul>
      <p class="muted">{{ zh ? '仅检查配置和本地运行文件，不联网试用服务。安装新工具后请重启 Agent。' : 'Checks configuration and local binaries only. Restart the Agent after installing tools.' }}</p>
    </template>
  </details>
</template>

<script setup>
import { computed, ref } from 'vue'
import HubIcon from './HubIcon.vue'
import { capabilities, refreshCapabilities } from '../composables/useAgentCapabilities.js'
import { capabilityLabel } from '../utils/agentEvents.js'
const props = defineProps({ lang: { type: String, required: true } })
const zh = computed(() => props.lang !== 'en-US')
const data = computed(() => capabilities.data)
const filter = ref('')
const filtered = computed(() => (data.value?.tools || []).filter(tool =>
  !filter.value || (tool.title + ' ' + tool.name).toLowerCase().includes(filter.value.toLowerCase())))
const enabled = computed(() => data.value?.tools.filter(t => t.available).length || 0)
const display = { cpp: 'C++', csharp: 'C#', javascript: 'JavaScript', typescript: 'TypeScript', powershell: 'PowerShell', php: 'PHP' }
const names = found => computed(() => (data.value?.languages || []).filter(t => t.installed === found)
  .map(t => display[t.name] || t.name[0].toUpperCase() + t.name.slice(1)))
const installed = names(true)
const missing = names(false)
</script>

<style scoped>
.inventory { font-size:.87rem; line-height:1.55; color:var(--hub-text); }
.inventory summary { cursor:pointer; }
.capability-filter { display:flex; align-items:center; gap:8px; margin:10px 0; padding:6px 10px; border:1px solid var(--hub-line); border-radius:10px; color:var(--hub-muted); }
.capability-filter:focus-within { border-color:var(--hub-accent); }
.capability-filter input { background:transparent; outline:none; border:0; font:inherit; color:inherit; width:100%; }
.capability-filter input::placeholder { color:var(--hub-muted); }
summary span { float: right; font-variant-numeric: tabular-nums; color: var(--hub-muted); }
.bar, li { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
.bar { margin: 12px 0; color: #c6bbd9; }
button { padding: 4px 9px; border: 1px solid #bba5e065; border-radius: 6px; background: #b491ff17; color: inherit; cursor: pointer; }
section { padding: 10px 12px; background: #ae9ada12; border-radius: 8px; }
h4, p { margin: 0 0 4px; }
ul { padding: 0; margin: 8px 0; list-style:none; max-height:min(410px,48vh); overflow:auto; }
li { padding: 7px 0; border-bottom: 1px solid #ffffff12; }
li span { text-align: right; color: var(--hub-muted); }
small { display: block; }
.muted, small { font-size:.8rem; color:var(--hub-muted); }
.approval_required { color: #e2c6ff; }
.available { color: var(--hub-good); }
.missing { color: var(--hub-warn); }
</style>
