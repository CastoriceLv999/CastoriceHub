<template>
  <section class="skills-panel">
    <header>
      <h3>可用技能</h3>
      <span v-if="items.length">已启用 {{ enabled }} / {{ items.length }}</span>
    </header>
    <p>根据当前任务和可用工具自动匹配。在 Agent 输入框输入 <code>$</code> 可选定技能。启用技能不会授予工具权限，停用技能也不会关闭工具。</p>
    <p v-if="capabilities.error" role="alert">无法获取技能清单，请检查后台服务。</p>
    <p v-if="capabilities.data?.invalid_skills" role="alert">有 {{ capabilities.data.invalid_skills }} 个技能包未通过检查，已跳过。</p>
    <input v-model.trim="query" class="filter" placeholder="搜索技能名称、用途或工具" aria-label="搜索技能" type="search" />
    <p v-if="capabilities.loading">正在读取技能…</p>
    <p v-else-if="!filtered.length">没有匹配的技能。</p>
    <div class="skill-grid">
      <article v-for="skill in filtered" :key="skill.name">
        <label>
          <strong>{{ skill.title }}</strong>
          <input type="checkbox" :checked="!modelValue.includes(skill.name)" @change="toggle(skill.name)" />
        </label>
        <code>${{ skill.name }}</code>
        <p>{{ skill.description }}</p>
        <small v-if="!skill.available" class="warn">当前环境缺少可用工具</small>
        <small v-else-if="skill.team">团队任务汇总时匹配</small>
        <small v-else-if="skill.tools.some(name => name.startsWith('mcp_'))">{{ capabilities.data?.routing?.mcp ? '智能选择可推荐，操作前需确认' : '需先选择对应的 MCP 工具' }}</small>
        <small v-else-if="skill.tools.length">{{ skill.tools.map(display).join(' · ') }}</small>
      </article>
    </div>
    <p>保存设置后对新任务生效。完全离线与外部客户端授权仍按原设置执行。</p>
  </section>
</template>

<script setup>
import { computed, ref } from 'vue'
import { capabilities } from '../composables/useAgentCapabilities.js'
const props = defineProps({ modelValue: { type: Array, default: () => [] } })
const emit = defineEmits(['update:modelValue'])
const query = ref('')
const items = computed(() => capabilities.data?.skills || [])
const display = name => capabilities.data?.tools.find(t => t.name === name)?.title || name
const enabled = computed(() => items.value.filter(s => !props.modelValue.includes(s.name)).length)
const filtered = computed(() => items.value.filter(s =>
  [s.name, s.title, s.description, ...s.tools, ...s.tools.map(display)].join(' ').toLowerCase().includes(query.value.toLowerCase())))
function toggle(name) {
  const disabled = new Set(props.modelValue)
  if (disabled.has(name)) disabled.delete(name)
  else disabled.add(name)
  emit('update:modelValue', [...disabled])
}
</script>

<style scoped>
.skills-panel header, .skill-grid label { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.skills-panel h3 { margin: 0; }
.skills-panel p { font-size: 13px; line-height: 1.65; margin: 8px 0 12px; color: var(--hub-muted); }
.skills-panel header span, small { color: var(--hub-muted); font-size: 12px; }
.skill-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(265px, 100%), 1fr)); gap: 12px; }
.skill-grid article { display: flex; flex-direction: column; gap: 4px; border: 1px solid var(--hub-line); border-radius: 12px; padding: 14px; background: var(--settings-subtle); }
.skill-grid label { cursor: pointer; margin: 0; }
.skill-grid input { accent-color: #c7a4ff; width: 17px; height: 17px; }
.skills-panel code { font-size: 12px; color: var(--hub-accent); overflow-wrap: anywhere; }
.skill-grid small { margin-top: auto; line-height: 1.6; }
.skills-panel .filter { margin: 0 0 16px; width: 100%; }
.skills-panel .warn, .skills-panel [role=alert] { color: #ffd19a; }
</style>
