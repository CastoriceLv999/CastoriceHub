<template>
  <div class="install-panel">
    <div class="install-row">
      <span>{{ item.package_source }} · {{ item.active ? '运行中 · ' + item.active + ' 个会话' : item.installed ? '已安装' : '未安装' }}</span>
      <button v-if="running" type="button" :disabled="item.job.state === 'cancelling'" @click="emit('manage', item, true)">
        {{ item.job.state === 'cancelling' ? '取消中…' : '取消安装' }}
      </button>
      <button v-else type="button" :disabled="disabled || !!installing || !!item.active || !!item.prerequisite"
        @click="confirming = !confirming">{{ confirming ? '收起' : item.installed ? '修复安装' : '一键安装' }}</button>
    </div>
    <p v-if="item.prerequisite" class="warn">{{ item.prerequisite }}</p>
    <p v-if="item.job" role="status" :class="{ warn: item.job.state === 'failed' }">{{ item.job.detail }}</p>
    <progress v-if="running" aria-label="安装进行中"></progress>
    <div v-if="confirming && !running && !disabled && !installing && !item.active" class="review">
      <p>从 {{ item.package_source }} 下载并安装 {{ item.title }} v{{ item.version }} 及锁定依赖，启动一次服务验证连接。可能需要下载 Python 环境。安装不会授予工具操作权限。</p>
      <p v-if="item.installed">修复成功后会清理该服务由安装器创建的旧副本，保留原有脚本安装目录和权限设置。</p>
      <button type="button" @click="confirming = false; emit('manage', item, false)">确认安装</button>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
const props = defineProps({ item: Object, disabled: Boolean, installing: String })
const emit = defineEmits(['manage'])
const confirming = ref(false)
const running = computed(() => props.installing === props.item.id && ['running', 'cancelling'].includes(props.item.job?.state))
</script>

<style scoped>
.install-panel { margin-top: 10px; border-top: 1px solid var(--hub-line); padding-top: 10px; }
.install-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; color: var(--hub-muted); font-size: 13px; }
.review { border-radius: 10px; padding: 8px 12px; background: var(--settings-control); margin-top: 8px; }
.warn { color: var(--hub-warn); }
progress { width: 100%; height: 6px; accent-color: var(--hub-accent); }
</style>
