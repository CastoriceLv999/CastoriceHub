<template>
  <section class="presets">
    <div class="buttons">
      <button v-for="p in options" :key="p.id" type="button"
        :class="{primary: p.id === 'common' && p.added.length}" :disabled="busy || !p.added.length"
        :title="p.tools.map(t => t.title).join('、')" @click="$emit('add', p.tools)">
        {{ p.title }}{{ p.added.length ? ' +' + p.added.length : ' ✓' }}
      </button>
      <button type="button" :disabled="busy || !selected.length" @click="$emit('clear')">仅对话</button>
    </div>
    <p v-if="daily">常用工具包含{{ daily.tools.map(t => t.title).join('、') }}。选择组合会保留其他权限。</p>
    <p v-else-if="pending">本次申请没有可用的常用工具。配对后可在「管理权限」中追加。</p>
    <label v-if="policy" class="auto">
      <input type="checkbox" :disabled="busy || (!auto && !hasDaily)" :checked="auto"
        @change="$emit('auto', $event.target.checked)" />
      自动选择已授权的常用工具
    </label>
    <p v-if="policy">只在自动模式未指定工具时生效。明确选择仅对话、提交空列表或附带文档时不会自动补充权限。操作仍需确认。</p>
  </section>
</template>

<script setup>
import { computed } from 'vue'
import { commonNames, commonPolicy, profileOptions } from '../utils/accessProfiles.js'
const props = defineProps({ profiles: Array, catalog: Array, selected: Array, busy: Boolean, pending: Boolean })
defineEmits(['add', 'clear', 'auto'])
const options = computed(() => profileOptions(props.profiles, props.catalog, props.selected))
const daily = computed(() => options.value.find(p => p.id === 'common'))
const policy = computed(() => props.catalog.some(t => t.name === commonPolicy && t.available))
const auto = computed(() => props.selected.includes(commonPolicy))
const hasDaily = computed(() => commonNames.some(n => props.selected.includes(n)))
</script>

<style scoped>
.presets { margin: 12px 0; padding: 12px; background: var(--settings-subtle); border: 1px solid var(--hub-line); border-radius: 10px; }
.buttons, .auto { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.buttons button { padding: 6px 10px; }
.auto { font-weight: 600; margin-top: 10px; }
.auto input { width: auto; }
p { margin: 7px 0 0; font-size: 13px; line-height: 1.6; color: var(--hub-muted); }
</style>
