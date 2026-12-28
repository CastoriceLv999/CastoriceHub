<template>
  <details class="member" :class="'member-' + step.status">
    <summary>
      <span class="portrait">
        <img v-if="avatar && !missing" :src="avatar" alt="" loading="lazy" decoding="async" @error="missing = true" />
        <span v-else>{{ name.slice(0, 1) }}</span>
      </span>
      <span class="description">
        <span class="title"><strong>{{ name }}</strong>
          <span class="state" role="status">{{ state }}</span>
        </span>
        <span v-if="step.input?.index || step.input?.location" class="order">
          <template v-if="step.input?.index">#{{ step.input.index }} · </template>
          {{ step.input.location === 'cloud' ? (lang === 'en-US' ? 'Cloud' : '云端') : (lang === 'en-US' ? 'Local' : '本机') }}
          <template v-if="step.input.after?.length"> · {{ lang === 'en-US' ? 'After' : '前置' }} {{ step.input.after.map(i=>'#'+i).join(' / ') }}</template>
          <template v-if="step.input.attempt > 1"> · {{ lang === 'en-US' ? 'Retry' : '重试' }}</template>
        </span>
        <span class="task">{{ step.input?.task }}</span>
        <small v-if="step.input?.skills?.length" class="worker-skills">{{ step.input.skills.map(s => s.title).join(' · ') }}</small>
      </span>
      <svg width="15" height="15" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>
    </summary>
    <div class="report">{{ step.output || step.summary || state }}</div>
  </details>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { actor } from '../utils/teamProfiles.js'
import { capabilities } from '../composables/useAgentCapabilities.js'

const props = defineProps({ step: { type: Object, required: true }, lang: String })
const missing = ref(false)
const profile = computed(() => actor(capabilities.data?.team_profiles, props.step.input?.agent_id, props.step.input?.agent))
const name = computed(() => profile.value.name)
const avatar = computed(() => profile.value.avatar)
watch(avatar, () => { missing.value = false })
const state = computed(() => {
  const { status, label, detail } = props.step
  if (status === 'running') return detail || label
  const labels = { completed: ['已完成', 'Completed'], failed: ['未完成', 'Failed'], cancelled: ['已取消', 'Cancelled'] }
  return labels[status]?.[props.lang === 'en-US' ? 1 : 0] || status
})
</script>

<style scoped>
.member { --accent: #c5b6ff; margin: 4px 0; color: var(--hub-text); background: var(--hub-surface); border: 1px solid var(--hub-line); border-radius: 14px; }
.member-completed { --accent: var(--hub-good); }
.member-failed { --accent: #ffc0ae; }
.worker-skills { display: block; color: var(--accent); font-size: 11px; margin-top: 3px; }
.member-cancelled { --accent: var(--hub-muted); }
.member > summary { display: flex; align-items: center; list-style: none; cursor: pointer; padding: 11px 13px; gap: 12px; }
.member > summary::-webkit-details-marker { display: none; }
.member > summary:hover { background: #c5a5ff0d; border-radius: inherit; }
.portrait { flex: 0 0 34px; height: 34px; border-radius: 50%; display: grid; place-items: center; overflow: hidden; outline: 1px solid var(--accent); outline-offset: 2px; background: var(--hub-hover); }
.portrait img { width: 34px; height: 34px; object-fit: cover; }
.description { min-width: 0; flex: 1; overflow-wrap: anywhere; }
.title { display: flex; gap: 4px 12px; align-items: center; flex-wrap: wrap; font-size: 14px; }
.order { display: block; color: var(--hub-muted); margin-top: 4px; font-size: 11px; }
.state { font-size: 12px; color: var(--accent); display: inline-flex; align-items: center; gap: 6px; }
.state::before { content: ''; width: 6px; height: 6px; background: currentColor; border-radius: 50%; }
.member-running .state::before { box-shadow: 0 0 7px currentColor; }
.task { display: block; margin-top: 4px; font-size: 13px; line-height: 1.55; color: #e1d8f3; }
.member svg { flex: none; color:var(--hub-muted); transition:transform .28s var(--hub-ease); }
.member[open] svg { transform: rotate(180deg); }
.report { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.65; margin: 0 14px; padding: 10px 0 14px; border-top: 1px solid #d3c3ff26; font-size: 13px; }
.member:not([open]) .task { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:var(--hub-muted); }
.member:not([open]) .worker-skills { display:none; }
.member[open] { border-color:var(--hub-edge); }
@media (prefers-reduced-motion:no-preference) {
  .member[open] .report { animation:unfold .32s var(--hub-ease); }
  @keyframes unfold { from { opacity:0; transform:translateY(-5px); } }
}
</style>
