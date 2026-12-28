<template>
  <section class="conversation-shell" :aria-label="label('对话', 'Conversation')">
    <div v-if="canRestore" class="rewrite-notice" role="status">
      <span>{{ label('已从选定问题重新回答，原对话仍可恢复。', 'Conversation rewritten from the selected question. The previous version can be restored.') }}</span>
      <button :disabled="busy" @click="emit('restore-previous')">{{ label('恢复改写前对话', 'Restore previous conversation') }}</button>
    </div>
    <div ref="scrollRef" class="conversation-scroll" tabindex="0" @scroll="onScroll" @wheel.passive="onWheel" @touchstart.passive="followLatest = false" @keydown="onKeyScroll">
      <div ref="contentRef" class="conversation-messages" :class="{ 'is-empty': !messages.length && !streamingMsg }">
        <div v-if="!messages.length && !streamingMsg" class="conversation-empty">
          <div class="empty-avatar">
            <img :src="avatar" alt="" @error="missingLeader = true" />
            <HubIcon :name="agentMode ? 'team' : 'sparkles'" :size="19" />
          </div>
          <h2>{{ agentMode ? label('想让' + displayName + '帮你做什么？', 'What can ' + assistantName + ' help with?') : label('和' + displayName + '聊聊', 'Chat with ' + assistantName) }}</h2>
          <p>{{ agentMode ? label('描述任务，或输入 / 选择工具。', 'Describe a task, or type / to choose a tool.') : label('提个问题，或者发来一份文件。', 'Ask a question or share a file.') }}</p>
        </div>
        <article v-for="(msg, index) in visibleMessages" :key="messageKey(msg)" class="message-row" :class="{ 'from-user': msg.role === 'user', 'is-error': msg.isError || msg.isAgentError }">
          <span class="message-avatar" :class="{ rounded: appearance.avatar_shape === 'rounded' }" aria-hidden="true">
            <template v-if="msg.role === 'user'">
              <img v-if="appearance.user_avatar && !missingUser" :src="appearance.user_avatar" alt="" loading="lazy" @error="missingUser = true" />
              <HubIcon v-else name="user" :size="18" />
            </template>
            <img v-else :src="avatar" alt="" loading="lazy" @error="missingLeader = true" />
          </span>
          <div class="message-main">
            <div class="message-author">{{ msg.role === 'user' ? appearance.user_name : assistantName }}<span v-if="msg.role === 'user' && msg.command" class="command-label">/{{ msg.command }}</span><span v-if="msg === streamingMsg" class="live-label">{{ activity(msg) }}</span></div>
            <div v-if="msg.skills?.length" class="skill-matches">
              {{ label('匹配技能', 'Matched skills') }}
              <span v-for="skill in msg.skills" :key="skill.name" :title="'$' + skill.name">{{ skill.title }}</span>
            </div>
            <details v-if="msg.reasoning" class="reasoning-panel">
              <summary>{{ label('思考过程', 'Reasoning') }}</summary>
              <MessageContent :text="msg.reasoning" />
            </details>
            <div v-if="msg.isToolCalling" class="tool-label" role="status">{{ label('正在调用', 'Using') }} {{ toolName(msg.toolName) }}…</div>
            <div v-if="msg.toolCalls?.length || msg.tool_calls?.length" class="tool-label">
              <span v-for="(tool, i) in (msg.toolCalls || msg.tool_calls)" :key="i">✓ {{ toolName(tool.tool) }}</span>
            </div>
            <details v-if="msg.toolInfo" class="reasoning-panel"><summary>{{ label('工具执行', 'Tool execution') }}</summary><MessageContent :text="'```python\n' + msg.toolInfo + '\n```'" /></details>
            <details v-if="msg.steps?.length" class="progress-panel" :open="showSteps(msg)">
              <summary>
                <HubIcon :name="isTeam(msg) ? 'team' : 'tool'" :size="16" />
                <span>{{ stepHeading(msg) }}</span>
                <span v-if="msg === streamingMsg" class="latest-step">{{ activeStep(msg) }}</span>
                <HubIcon class="step-arrow" name="down" :size="14" />
              </summary>
              <ol class="agent-steps" :class="{ 'team-grid': isTeam(msg) }" :aria-label="label('执行步骤', 'Steps')">
                <li v-for="step in msg.steps" :key="step.id" :class="['agent-step', 'is-' + step.status, { 'full-step': step.tool !== 'subtask' }]">
                  <TeamTask v-if="step.tool === 'subtask'" :step="step" :lang="lang" />
                  <div v-else-if="step.tool === 'route_tools' && step.output?.mode === 'needs_tool' && !step.output.setup" class="tool-needs">
                    <div v-for="(need, pos) in step.output.requirements" :key="pos" class="tool-need">
                      <strong>{{ need.title }}</strong>
                      <span>{{ requirementLabel(need.state, lang) }}</span>
                      <code v-if="need.command && need.state === 'manual'">{{ need.command }}</code>
                    </div>
                    <button v-if="openMcpSettings" type="button" :disabled="busy" @click="openMcpSettings()">{{ label('查看 MCP 设置', 'View MCP settings') }}</button>
                  </div>
                  <details v-else>
                    <summary>
                      <span class="step-mark" aria-hidden="true">{{ stepMark(step.status) }}</span>
                      <span class="step-title">{{ step.status === 'running' ? step.label : toolTitle(step.tool, lang) }}</span>
                      <span v-if="step.status !== 'running' && step.summary" class="step-summary">{{ step.summary }}</span>
                      <span v-else-if="step.detail" class="step-summary">{{ step.detail }}</span>
                    </summary>
                    <div v-if="isLocalCode(step.tool)" class="step-body">
                      <template v-if="step.input?.code"><h5>{{ step.input.language || step.output?.language || 'Python' }}</h5><pre>{{ step.input.code }}</pre></template>
                      <template v-if="step.output?.cwd"><h5>{{ label('工作目录', 'Working directory') }}</h5><pre>{{ step.output.cwd }}</pre></template>
                      <template v-if="step.output?.stdout"><h5>{{ label('标准输出', 'Standard output') }}</h5><pre>{{ step.output.stdout }}</pre></template>
                      <template v-if="step.output?.result"><h5>{{ label('返回值', 'Result') }}</h5><pre>{{ step.output.result }}</pre></template>
                      <template v-if="step.output?.stderr"><h5>{{ label('标准错误', 'Standard error') }}</h5><pre>{{ step.output.stderr }}</pre></template>
                    </div>
                    <div v-else class="step-body">
                      <template v-if="step.input"><h5>{{ label('输入', 'Input') }}</h5><pre>{{ pretty(step.input) }}</pre></template>
                      <template v-if="step.output"><h5>{{ label('结果', 'Result') }}</h5><pre>{{ pretty(step.output) }}</pre></template>
                      <p v-if="!step.input && !step.output">{{ label('没有可显示的详细信息', 'No details to show') }}</p>
                    </div>
                  </details>
                  <progress v-if="step.status === 'running' && step.progress != null" :value="step.progress" max="1" :aria-label="step.label"></progress>
                  <progress v-else-if="step.tool === 'mcp_install' && step.status === 'running' && step.detail" :aria-label="step.label"></progress>
                </li>
              </ol>
            </details>
            <ApprovalGroup v-if="msg.approvals?.length">
              <div v-for="approval in pendingApprovals(msg)" :key="approval.id" class="approval-card" role="group" :aria-label="label('需要你的确认', 'Approval needed')">
                <div class="approval-heading">
                  <HubIcon name="shield" :size="18" />
                  <strong v-if="approval.tool === 'cloud_inference'">{{ label('确认本轮云端推理', 'Review cloud inference') }}</strong>
                  <strong v-else-if="approval.tool === 'cloud_export'">{{ label('确认向云端发送本机工具结果', 'Share local result with cloud provider') }}</strong>
                  <strong v-else>{{ label('需要你的确认：', 'Approval needed: ') }}{{ toolTitle(approval.tool, lang) }}</strong>
                </div>
                <template v-if="approval.tool === 'run_host_code'">
                  <p class="host-warning">{{ codeReview(approval.summary).warning }}</p>
                  <pre class="host-source" dir="ltr" tabindex="0">{{ codeReview(approval.summary).source }}</pre>
                </template>
                <pre v-else class="approval-summary" dir="ltr" tabindex="0">{{ approval.summary }}</pre>
                <div v-if="approval.targets?.length" class="approval-targets">
                  <label v-for="(target, index) in approval.targets" :key="index" class="approval-target">
                    <input v-model="approval.targetIndex" type="radio" :name="'approval-' + approval.id" @change="scopes.delete(approval)" :value="index" :disabled="approval.state !== 'pending'" />
                    <span>{{ target }}</span>
                  </label>
                </div>
                <p v-if="approval.choices?.includes('always') && approval.choices.includes('once')">
                  {{ label('“始终允许”只记住这个目标。可在设置 → 数据与隐私中撤销。', 'Always allow remembers this target. Revoke it in Settings → Data and privacy.') }}
                </p>
                <p v-if="approval.cost">{{ label('预计费用约 ', 'Estimated cost: about ') }}{{ formatCost(approval.cost.amount, approval.cost.currency, lang) }}{{ label('（估算，按设置中的费用上限检查）', ' (estimate; checked against the cost caps in Settings)') }}</p>
                <p v-if="approval.error" class="approval-error" role="alert">{{ approval.error }}</p>
                <div class="approval-actions">
                  <button type="button" :disabled="approval.state !== 'pending'" @click="emit('approve', { approvalId: approval.id, approved: false })">{{ label('拒绝', 'Decline') }}</button>
                  <div v-if="scopeChoices(approval).length > 1" class="approval-scope">
                    <select :value="selectedScope(approval)" :aria-label="label('授权范围', 'Approval scope')" :disabled="!canApprove(approval)"
                      @change="setScope(approval, $event.target.value)">
                      <option v-for="scope in scopeChoices(approval)" :key="scope" :value="scope">{{ scopeName(approval, scope) }}</option>
                    </select>
                    <HubIcon name="down" :size="13" />
                  </div>
                  <button v-if="!approval.choices?.length || scopeChoices(approval).length" type="button" class="allow" :disabled="!canApprove(approval)"
                    @click="accept(approval, selectedScope(approval))">
                    {{ approval.state === 'sending' ? label('提交中…', 'Sending…') : scopeChoices(approval).length === 1 ? scopeName(approval, selectedScope(approval)) : label('允许', 'Allow') }}
                  </button>
                </div>
              </div>
            </ApprovalGroup>
            <div class="message-surface">
              <form v-if="editingMessage === msg" class="message-editor" @submit.prevent="saveEdit(index)">
                <textarea v-model="editText" :aria-label="label('编辑问题', 'Edit question')" rows="4" @keydown.esc.prevent="editingMessage = null"></textarea>
                <div v-if="editFiles.length" class="edit-files"><span v-for="(file, fileIndex) in editFiles" :key="file.file_id">{{ file.filename }} <button type="button" @click="editFiles.splice(fileIndex, 1)" :aria-label="label('移除附件', 'Remove attachment')">×</button></span></div>
                <p>{{ label('保存后将从这个问题重新回答并替换后续对话。你可以恢复改写前的对话。', 'Saving regenerates from this question and replaces later turns. You can restore the previous conversation.') }}</p>
                <div><button type="button" @click="editingMessage = null">{{ label('取消', 'Cancel') }}</button><button type="submit" :disabled="busy || !editText.trim()">{{ label('保存并重新生成', 'Save and regenerate') }}</button></div>
              </form>
              <MessageContent v-else-if="msg.content" :text="msg.content" :citations="msg.citations || []" @cite="id => openCitation(msg, id)" />
              <div v-else-if="msg === streamingMsg && !pendingApprovals(msg).length" class="typing-indicator" role="status" :aria-label="label('正在等待回复', 'Waiting for a reply')"><i></i><i></i><i></i></div>
              <div v-if="msg.images?.length" class="message-images">
                <button v-for="(image, i) in msg.images" :key="i" @click="openPreview(image.url)" :aria-label="image.title || label('预览图片', 'Preview image')"><img :src="image.url" :alt="image.title || ''" loading="lazy" /><span>{{ image.title }}</span></button>
              </div>
              <div v-if="msg.videos?.length" class="message-videos">
                <video v-for="video in msg.videos" :key="video.url" :src="video.url" controls preload="metadata" :aria-label="video.title || label('生成的视频', 'Generated video')"></video>
              </div>
              <template v-for="item in msg.charts || []" :key="item.artifactId">
                <ChartCard v-if="item.spec" :chart="item.spec" />
                <p v-else class="message-state">{{ label('无法显示图表：数据格式不正确。', 'Could not show the chart: its data is not in the expected format.') }}</p>
              </template>
              <div v-if="msg.files?.length" class="message-files">
                <template v-for="file in msg.files" :key="file.file_id">
                  <button v-if="file.type === 'image'" @click="openPreview(file.url)" :aria-label="file.filename"><img :src="file.url" :alt="file.filename" /></button>
                  <span v-else>▧ {{ file.filename }}</span>
                </template>
              </div>
              <div v-if="msg.searchResults?.length" class="message-sources">
                <template v-for="(source, i) in msg.searchResults" :key="i"><a v-if="safeLink(source.url)" :href="source.url" target="_blank" rel="noopener noreferrer">{{ source.title || source.url }}</a></template>
              </div>
              <div v-if="msg.citations?.length" class="message-sources" :aria-label="label('来源', 'Sources')">
                <template v-for="(citation, i) in msg.citations" :key="citation.id">
                  <a v-if="citationKind(citation) === 'web'" :href="citation.url" target="_blank" rel="noopener noreferrer" :title="citation.quote || citation.url">[{{ i + 1 }}] {{ citation.title || citation.url }}</a>
                  <button v-else type="button" class="document-source" :title="citation.quote || ''" @click="openCitation(msg, citation.id)">[{{ i + 1 }}] ▧ {{ citation.title }}<template v-if="citation.page"> · {{ pageLabel(citation.page, lang) }}</template></button>
                </template>
              </div>
            </div>
            <span v-if="msg.agentError && !msg.isAgentError" class="message-state agent-notice" role="status">⚠ {{ msg.agentError.message }}</span>
            <span v-if="msg.usage && msg !== streamingMsg" class="message-usage">{{ usageText(msg.usage) }}</span>
            <span v-if="msg.isInterrupted" class="message-state" role="status">{{ label('生成因刷新或关闭页面而中断，可重新生成。', 'Generation was interrupted by a reload or closing the page. You can regenerate.') }}</span>
            <span v-else-if="msg.isStopped" class="message-state">{{ label('已停止生成', 'Generation stopped') }}</span>
            <div v-if="msg !== streamingMsg" class="message-actions">
              <button type="button" @click="copyMessage(msg)" :aria-label="copied === msg ? label('已复制', 'Copied') : label('复制消息', 'Copy message')" :title="label('复制消息', 'Copy message')">
                <HubIcon :name="copied === msg ? 'check' : 'copy'" :size="15" />
              </button>
              <button v-if="msg.role === 'user'" type="button" :disabled="busy" @click="startEdit(msg)" :aria-label="label('编辑', 'Edit')" :title="label('编辑', 'Edit')"><HubIcon name="edit" :size="15" /></button>
              <button v-else-if="hasQuestion(index)" type="button" :disabled="busy" @click="emit('regenerate', index)" :aria-label="regenerateLabel(msg)" :title="regenerateLabel(msg)"><HubIcon name="refresh" :size="15" /></button>
              <button type="button" :disabled="busy" @click="deleteMessage(index)" :aria-label="label('删除消息', 'Delete message')" :title="label('删除消息', 'Delete message')"><HubIcon name="trash" :size="15" /></button>
            </div>
          </div>
        </article>
      </div>
    </div>
    <Transition name="latest">
    <button v-if="!followLatest && messages.length" class="jump-latest" @click="jumpToLatest"><HubIcon name="down" :size="14" /> {{ label('回到最新', 'Jump to latest') }}</button>
    </Transition>
    <CitationViewer :citation="openedCitation" @close="openedCitation = null" />
    <div v-if="undoState || copyError" class="conversation-notice" role="status">
      <template v-if="undoState">{{ label('消息已删除', 'Message deleted') }} <button :disabled="busy" @click="undoDelete">{{ label('撤销', 'Undo') }}</button></template>
      <template v-else>{{ label('复制失败，请选中文字手动复制', 'Copy failed. Select the text to copy manually.') }}</template>
    </div>
  </section>
</template>

<script setup>
import HubIcon from './HubIcon.vue'
import hubAvatar from '../assets/hub-avatar.png'
import ApprovalGroup from './ApprovalGroup.vue'
import { computed, inject, ref, shallowReactive, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { defineAsyncComponent, h } from 'vue'
import CitationViewer from './CitationViewer.vue'
import { citationKind, numberCitations, pageLabel } from '../utils/citations.js'
import ChartCard from './ChartCard.vue'
import TeamTask from './TeamTask.vue'
import { requirementLabel } from '../utils/agentEvents.js'
import { copyText } from '../utils/clipboard.js'
import { defaultAppearance } from '../composables/useApplicationSettings.js'
import { codeReview, formatCost, isLocalCode, toolTitle } from '../utils/agentEvents.js'
import { actor } from '../utils/teamProfiles.js'
import { capabilities } from '../composables/useAgentCapabilities.js'
const appearance = inject('appAppearance', ref(defaultAppearance))
// Empty conversations and the overview do not need the Markdown parser or code highlighter.
const MessageContent = defineAsyncComponent({
  loader: () => import('./MessageContent.vue'),
  onError(error, retry, fail, attempts) { if (attempts < 2) retry(); else fail() },
  errorComponent: {
    inheritAttrs: false,
    props: ['text'],
    render() { return h('div', {style:{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}, this.text) }
  }
})
const props = defineProps({ messages: { type: Array, default: () => [] }, streamingMsg: Object, busy: Boolean, canRestore: Boolean, agentMode: Boolean })
const leader = computed(() => actor(capabilities.data?.team_profiles, 'castorice', 'Castorice'))
const assistantName = computed(() => (props.agentMode ? leader.value.name : appearance.value.assistant_name) || 'Castorice')
const displayName = computed(() => assistantName.value === 'Castorice' ? '遐蝶' : assistantName.value)
// The shell keeps conversations mounted. Defer the Full animated portrait until the Agent view is first used.
const page = inject('hubPage', ref(props.agentMode ? 'agent' : 'chat'))
const ready = inject('hubReady', ref(true))
const agentVisited = ref(false)
watch([page, ready], ([view, active]) => {
  if (active && view === 'agent') agentVisited.value = true
}, { immediate: true })
const assistantAvatar = computed(() => props.agentMode
  ? (agentVisited.value && !capabilities.loading ? leader.value.avatar : '')
  : appearance.value.assistant_avatar)
const missingLeader = ref(false)
const missingUser = ref(false)
const avatar = computed(() => !missingLeader.value && assistantAvatar.value || hubAvatar)
watch(assistantAvatar, () => { missingLeader.value = false })
watch(() => appearance.value.user_avatar, () => { missingUser.value = false })
const isTeam = msg => msg.steps.some(step => step.tool === 'subtask')
const showSteps = msg => (msg === props.streamingMsg && isTeam(msg)) || msg.steps.some(step => step.status === 'failed' || step.output?.mode === 'needs_tool')
const activeStep = msg => msg.steps.findLast(step => step.status === 'running' && step.tool !== 'subtask')?.label
function stepHeading(msg) {
  const count = msg.steps.length
  const tasks = msg.steps.filter(step => step.tool === 'subtask')
  if (!tasks.length) return label('执行步骤 · ' + count, 'Steps · ' + count)
  const agents = new Set(tasks.map(step => step.input?.agent_id || step.input?.agent).filter(Boolean))
  return label('团队协作', 'Team') + (agents.size ? ' · ' + agents.size + label(' 位成员', ' members') : '') + ' · ' + count + label(' 步', ' steps')
}
function activity(msg) {
  const live = msg.steps?.find(step => step.status === 'running' && ['plan', 'cloud_review', 'cloud_tool'].includes(step.tool))
  if (live) return live.label
  const tasks = msg.steps?.filter(step => step.tool === 'subtask') || []
  if (!tasks.length) return label('正在生成', 'Generating')
  const total = msg.steps.find(step => step.tool === 'plan')?.input?.count || tasks.length
  const settled = new Set(tasks.filter(step => step.status !== 'running').map(step => step.input?.index || step.id))
  for (const task of tasks) if (task.status === 'running') settled.delete(task.input?.index || task.id)
  const done = settled.size + msg.steps.filter(step => step.tool === 'dependency').length
  if (done >= total) return label('正在汇总', 'Summarizing')
  const liveTasks = tasks.filter(task => task.status === 'running')
  const active = liveTasks.filter(task => task.detail).length
  const queued = liveTasks.length - active
  const counts = [label('已结束 ', 'Finished ') + done + '/' + total]
  if (active) counts.push(label('执行中 ', 'Active ') + active)
  if (queued) counts.push(label('排队中 ', 'Queued ') + queued)
  return counts.join(' · ')
}
const emit = defineEmits(['update:messages', 'edit-message', 'regenerate', 'restore-previous', 'approve'])
const lang = inject('currentLang', ref('zh-CN'))
const openMcpSettings = inject('openMcpSettings', null)
const label = (zh, en) => lang.value === 'en-US' ? en : zh
const regenerateLabel = msg => msg.isError || msg.isAgentError ? label('重试', 'Retry') : label('重新生成','Regenerate')
const preview = inject('imagePreview')
const openPreview = url => preview?.value?.open?.(url)
const safeLink = url => /^https?:\/\//i.test(url || '')
// A document citation opens in CitationViewer: the PDF page with the passage marked, or the passage.
const openedCitation = ref(null)
watch(page, () => {
  openedCitation.value = null
  for (const media of contentRef.value?.querySelectorAll('video') || []) {
    if (!media.paused) media.pause()
  }
})
function openCitation(msg, id) {
  const citation = msg.citations?.find(item => item.id === id)
  if (!citation) return
  if (citationKind(citation) === 'web') window.open(citation.url, '_blank', 'noopener,noreferrer')
  else openedCitation.value = citation
}
const visibleMessages = computed(() => props.streamingMsg ? [...props.messages, props.streamingMsg] : props.messages)
const editingMessage = ref(null)
const editText = ref('')
const editFiles = ref([])
const hasQuestion = index => props.messages.slice(0, index).some(message => message.role === 'user')
function startEdit(message) { editingMessage.value = message; editText.value = message.command ? `/${message.command} ${message.content}` : message.content; editFiles.value = [...(message.files || [])] }
function saveEdit(index) {
  if (props.busy || !editText.value.trim()) return
  emit('edit-message', { index, text: editText.value.trim(), files: editFiles.value })
  editingMessage.value = null
}
watch(() => props.busy, busy => { if (busy) editingMessage.value = null })
watch(() => props.messages, messages => { if (editingMessage.value && !messages.includes(editingMessage.value)) editingMessage.value = null })
const ids = new WeakMap()
let sequence = 0
function messageKey(msg) { if (!ids.has(msg)) ids.set(msg, ++sequence); return ids.get(msg) }
const STEP_MARKS = { running: '✦', completed: '✓', failed: '✕', declined: '⊘', cancelled: '■' }
const stepMark = status => STEP_MARKS[status] || '•'
const pendingApprovals = msg => msg === props.streamingMsg ? (msg.approvals || []).filter(approval => ['pending', 'sending'].includes(approval.state)) : []
const canApprove = approval => approval.state === 'pending' && (!approval.targets?.length ||
  Number.isInteger(approval.targetIndex) && approval.targetIndex >= 0 && approval.targetIndex < approval.targets.length)
// Scope belongs to a single live request and target. It must never become a saved preference.
const scopes = shallowReactive(new WeakMap())
const scopeChoices = approval => ['once', 'session', 'always'].filter(scope => approval.choices?.includes(scope))
function selectedScope(approval) {
  const choices = scopeChoices(approval)
  const picked = scopes.get(approval)
  return picked && picked.target === approval.targetIndex && choices.includes(picked.scope) ? picked.scope : choices[0]
}
function setScope(approval, scope) {
  if (canApprove(approval) && scopeChoices(approval).includes(scope)) scopes.set(approval, { scope, target:approval.targetIndex })
}
function scopeName(approval, scope) {
  if (scope === 'session') return label('本次会话允许', 'Allow for session')
  if (scope === 'always') return label('始终允许', 'Always allow')
  if (approval.tool === 'mcp_install') return label('安装并继续', 'Install and continue')
  if (approval.tool === 'mcp_activate') return label('仅本轮加载', 'Load for this turn')
  return label('仅本次', 'Allow once')
}
function accept(approval, scope) {
  if (!canApprove(approval) || (approval.choices?.length && !scopeChoices(approval).includes(scope))) return
  emit('approve', { approvalId: approval.id, approved: true, scope, targetIndex: approval.targetIndex })
}
function pretty(value) {
  const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
  return text.length > 4000 ? text.slice(0, 4000) + '\n…' : text
}
function usageText(usage) {
  const tokens = `${label('用量', 'Usage')}: ${usage.inputTokens ?? 0} + ${usage.outputTokens ?? 0} tokens`
  return usage.cost == null ? `${tokens} · ${label('费用未知', 'cost unknown')}` : `${tokens} · ${label('约', 'about')} ${formatCost(usage.cost, usage.currency, lang.value)}`
}
const toolName = name => ({ web_search: '联网搜索', web_extractor: '网页提取', code_interpreter: '代码执行', web_search_image: '文字搜图', image_search: '以图搜图' }[name] || name || label('工具', 'Tool'))
const scrollRef = ref(null)
const contentRef = ref(null)
const followLatest = ref(true)
let previousTop = 0
let frame
let resizeObserver
function onScroll() {
  const element = scrollRef.value
  if (!element?.clientHeight) return
  const nearBottom = element.scrollHeight - element.clientHeight - element.scrollTop < 48
  if (element.scrollTop < previousTop - 2) followLatest.value = false
  if (nearBottom) followLatest.value = true
  previousTop = element.scrollTop
}
function onWheel(event) { if (event.deltaY < 0) followLatest.value = false }
function onKeyScroll(event) { if (['ArrowUp', 'PageUp', 'Home'].includes(event.key)) followLatest.value = false }
function scheduleScroll() {
  cancelAnimationFrame(frame)
  if (!followLatest.value) return
  frame = requestAnimationFrame(() => {
    if (!followLatest.value || !scrollRef.value?.clientHeight) return
    scrollRef.value.scrollTop = scrollRef.value.scrollHeight
    previousTop = scrollRef.value.scrollTop
  })
}
function jumpToLatest() { followLatest.value = true; nextTick(scheduleScroll) }
watch(() => [props.messages.length, props.streamingMsg?.content, props.streamingMsg?.reasoning, props.streamingMsg?.images?.length, props.streamingMsg?.toolInfo,
  props.streamingMsg?.steps?.length, props.streamingMsg?.approvals?.length, props.streamingMsg?.videos?.length, props.streamingMsg?.charts?.length], scheduleScroll, { flush: 'post' })
watch(() => props.messages.at(-1), (last, previous) => { if (last !== previous && last?.role === 'user') jumpToLatest() })
watch(() => props.messages, (messages) => {
  if (undoState.value && !sameMessages(messages, undoState.value.after)) undoState.value = null
  if (!messages.length || messages.length > 0 && messages[0] !== firstMessage) jumpToLatest()
  firstMessage = messages[0]
}, { flush: 'post' })
let firstMessage = props.messages[0]
const copied = ref(null)
const copyError = ref(false)
const undoState = ref(null)
let copyTimer
let undoTimer
const sameMessages = (left, right) => left.length === right.length && left.every((msg, i) => msg === right[i])
async function copyMessage(msg) {
  try {
    await copyText(msg.content ? numberCitations(msg.content, msg.citations) : (msg.images || []).map(image => image.url).join('\n'))
    copied.value = msg
    copyError.value = false
    clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copied.value = null }, 2000)
  } catch {
    copyError.value = true
    copied.value = null
    clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copyError.value = false }, 4000)
  }
}
function deleteMessage(index) {
  if (props.busy) return
  const before = [...props.messages]
  const after = before.filter((_, i) => i !== index)
  undoState.value = { before, after }
  emit('update:messages', after)
  clearTimeout(undoTimer)
  undoTimer = setTimeout(() => { undoState.value = null }, 8000)
}
function undoDelete() {
  if (props.busy || !undoState.value || !sameMessages(props.messages, undoState.value.after)) return
  emit('update:messages', undoState.value.before)
  undoState.value = null
  clearTimeout(undoTimer)
}
onMounted(() => {
  resizeObserver = new ResizeObserver(scheduleScroll)
  resizeObserver.observe(contentRef.value)
  resizeObserver.observe(scrollRef.value)
  scheduleScroll()
})
onBeforeUnmount(() => { resizeObserver?.disconnect(); cancelAnimationFrame(frame); clearTimeout(copyTimer); clearTimeout(undoTimer) })
defineExpose({ jumpToLatest })
</script>

<style scoped>
.conversation-shell { position:relative; display:flex; flex-direction:column; flex:1; min-height:0; min-width:0; overflow:hidden; color:var(--hub-text); }
.rewrite-notice { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; padding: 10px 16px; border-bottom: 1px solid #ffffff16; color: var(--hub-muted); font-size: 12px; }
.rewrite-notice button, .message-editor button { color: #e2d1ff; background: #b79ae71a; border: 1px solid #b79ae740; border-radius: 7px; padding: 6px 10px; cursor: pointer; }
.message-editor textarea { width: 100%; resize: vertical; min-height: 80px; background: #121026ba; border: 1px solid #b79ae766; border-radius: 8px; color: white; font: inherit; padding: 10px; }
.message-editor p, .message-state { color: var(--hub-muted); font-size: 12px; line-height: 1.6; }
.message-editor > div { display: flex; justify-content: flex-end; gap: 8px; }
.message-editor .edit-files { flex-wrap: wrap; justify-content: flex-start; margin-top: 8px; font-size: 12px; }
.conversation-scroll {
  min-height:0; flex:1; overflow-y:auto; overflow-x:hidden; overscroll-behavior:contain; scrollbar-width:thin;
  mask-image:linear-gradient(transparent,#000 12px,#000 calc(100% - 14px),transparent);
}
.conversation-scroll:focus-visible { outline:2px solid var(--hub-accent); outline-offset:-3px; }
.conversation-messages { width:min(100%,880px); margin:auto; padding:20px 6px 24px; display:flex; flex-direction:column; gap:22px; }
.conversation-messages.is-empty { padding:14px 10px; min-height:100%; }
.conversation-empty { text-align:center; margin:auto; padding:8px; color:var(--hub-muted); }
.empty-avatar { width:68px; height:68px; margin:auto; position:relative; }
.empty-avatar img { width:100%; height:100%; object-fit:cover; filter:drop-shadow(0 7px 14px #0c102c4f); }
.empty-avatar svg { position:absolute; bottom:-1px; right:-3px; color:var(--hub-accent); filter:drop-shadow(0 1px 3px #121130); }
.conversation-empty h2 { font-size:clamp(1.18rem,2vw,1.55rem); font-weight:550; margin:14px 0 7px; color:var(--hub-text); }
.conversation-empty p { margin:0; line-height:1.6; font-size:.9rem; }
.message-row { display:flex; align-items:flex-start; gap:12px; min-width:0; overflow-wrap:anywhere; }
.message-avatar { width:35px; height:35px; border-radius:50%; display:grid; place-items:center; color:var(--hub-muted); background:var(--hub-hover); border:1px solid var(--hub-edge); flex:none; overflow:hidden; }
.message-avatar.rounded { border-radius:12px; }
.message-avatar img { width:100%; height:100%; object-fit:cover; }
.message-main { min-width:0; flex:1; }
.message-author { color:var(--hub-muted); font-weight:500; font-size:.84rem; margin:3px 0 3px; display:flex; flex-wrap:wrap; gap:5px 12px; align-items:center; }
.live-label { color:var(--hub-accent); font-size:.78rem; font-weight:400; }
.skill-matches { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 5px 0 9px; color: #d7c9ed; font-size: 12px; }
.skill-matches span { padding: 2px 8px; border-radius: 12px; border: 1px solid #dfcfff40; background: #3c226759; color: #f4ebff; }
.tool-needs, .tool-need { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.tool-needs { justify-content: space-between; width: 100%; padding: 8px 0; }
.tool-need span { font-size: 13px; color: #ffdbaf; }
.tool-needs button { border: 1px solid #ddd0ff66; padding: 5px 11px; border-radius: 12px; color: inherit; background: #53407060; cursor: pointer; }
.tool-needs button:disabled { opacity: .55; }
.command-label { padding: 0 6px; border-radius: 6px; background: #2a2150; color: #d9c8ff; font-family: ui-monospace, Consolas, monospace; font-size: 11px; }
.message-surface { color:var(--hub-text); font-size:var(--message-font-size,1rem); padding: 6px 0; min-width: 0; }
.from-user { flex-direction: row-reverse; }
.from-user .message-main { flex: 0 1 auto; max-width: 80%; }
.from-user .message-author, .from-user .message-actions { justify-content: flex-end; }
.from-user .message-surface { border: 1px solid #b6a0e138; background:var(--hub-hover); border-radius:16px 6px 16px 16px; padding:9px 14px; }
.message-actions { display:flex; gap:2px; padding-top:4px; }
.message-actions button, .conversation-notice button { background: transparent; border: 0; display:inline-flex; align-items:center; color:var(--hub-muted); font:inherit; font-size:12px; border-radius:8px; padding:6px; transition:background-color .22s; cursor: pointer; }
.message-actions button:hover, .message-actions button:focus-visible { color: #f2e9ff; background: #ffffff12; }
button:focus-visible, summary:focus-visible { outline: 2px solid #c7b0ff; outline-offset: 2px; }
button:disabled { opacity: .35; cursor: not-allowed; }
.reasoning-panel { border-left: 2px solid #b6a0e144; padding: 6px 12px; margin: 6px 0 12px; color: var(--hub-muted); font-size: 13px; }
.reasoning-panel summary { cursor:pointer; padding:5px 0; }
.tool-label { display: flex; flex-wrap: wrap; gap: 8px; color: var(--hub-muted); font-size: 12px; margin-bottom: 6px; }
.is-error .message-surface { color: #ffd0cc; border-left: 2px solid #d98d88; padding-left: 12px; }
.message-images { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; margin-top: 12px; }
.message-images button { background: #ffffff08; border: 1px solid #ffffff18; border-radius: 10px; overflow: hidden; color: #d4ccdf; cursor: pointer; text-align: left; }
.message-images img { display: block; width: 100%; height: 150px; object-fit: cover; }
.message-images span { display: block; padding: 8px; font-size: 12px; }
.message-files { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.message-files button { background: none; border: 0; cursor: pointer; }
.message-files img { width: 80px; height: 70px; object-fit: cover; border-radius: 8px; }
.message-files span { font-size: 12px; color: var(--hub-muted); }
.message-sources { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.message-sources a { font-size: 12px; color: #d4c1ff; }
.document-source { font: inherit; font-size: 12px; color: #d4c1ff; background: none; border: 0; padding: 0; cursor: pointer; text-decoration: underline dotted; text-underline-offset: 3px; }
.document-source:hover, .document-source:focus-visible { color: #efe6ff; outline: 2px solid #b7a0f7; outline-offset: 2px; border-radius: 3px; }
.message-videos { display: grid; gap: 10px; margin-top: 12px; }
.message-videos video { width: 100%; max-height: 360px; border-radius: 10px; background: #000; }
.agent-steps { list-style: none; margin: 4px 0 10px; padding: 0 0 0 10px; border-left: 2px solid #b6a0e144; display: flex; flex-direction: column; gap: 4px; }
.team-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 310px), 1fr)); gap: 0 12px; border: 0; padding: 0; }
.team-grid > li { min-width: 0; }
.team-grid > .full-step { grid-column: 1 / -1; }
.progress-panel { margin:6px 0 8px; }
.progress-panel > summary { display:flex; gap:8px; align-items:center; list-style:none; cursor:pointer; border-radius:11px; padding:8px 11px; color:var(--hub-muted); background:var(--hub-hover); font-size:.83rem; }
.progress-panel > summary:hover { color:var(--hub-text); }
.progress-panel .latest-step { min-width:0; text-overflow:ellipsis; overflow:hidden; white-space:nowrap; }
.progress-panel .step-arrow { margin-left:auto; transition:transform .27s var(--hub-ease); }
.progress-panel[open] .step-arrow { transform:rotate(180deg); }
.agent-step { min-width:0; }
.agent-step:not(.full-step):has(.member[open]) { grid-column:1 / -1; }
.agent-step details[open] .step-body,.progress-panel[open] > ol { animation:reveal .3s var(--hub-ease); }
@keyframes reveal { from { opacity:0; transform:translateY(-5px); } }
.agent-step summary { display: flex; gap: 8px; align-items: baseline; cursor: pointer; color: var(--hub-muted); font-size: 13px; padding: 3px 0; }
.agent-step .step-mark { width: 14px; text-align: center; color: #c7b0ff; }
.agent-step.is-failed .step-mark, .agent-step.is-failed .step-summary { color: #ffb4ad; }
.agent-step.is-declined .step-mark, .agent-step.is-cancelled .step-mark { color: var(--hub-muted); }
.agent-step.is-running .step-mark { animation: breathe 1.2s infinite; }
.step-title { color: #eee6fb; }
.step-summary { color: var(--hub-muted); font-size: 12px; }
.step-body { padding: 4px 0 6px 22px; color: var(--hub-muted); font-size: 12px; }
.step-body h5 { margin: 6px 0 2px; font-size: 12px; font-weight: 500; color: #ddd3ef; }
.step-body pre, .approval-card pre { margin: 0; max-height: 220px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; background:#070f2455; border-radius: 8px; padding: 8px 10px; font: 12px/1.6 Consolas, monospace; }
.agent-step progress { display: block; width: calc(100% - 22px); height: 4px; margin: 2px 0 4px 22px; accent-color: #c7b0ff; }
.approval-card { margin: 8px 0 12px; padding: 12px 14px; border:1px solid var(--hub-edge); border-radius:17px; background:var(--hub-surface); color:var(--hub-text); font-size:.88rem; box-shadow:0 7px 22px #060a1a24; display: flex; flex-direction: column; gap: 8px; }
.approval-card p { margin: 0; color: var(--hub-muted); }
.approval-card .host-warning { color: #ffdfac; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
.approval-card .host-source { max-height: 38vh; font-size: 13px; tab-size: 4; unicode-bidi: isolate; }
.approval-card .approval-error { color: #ffb4ad; }
.approval-heading,.approval-actions { display:flex; align-items:center; flex-wrap:wrap; gap:8px; }
.approval-heading svg { color:var(--hub-accent); }
.approval-actions { justify-content:flex-end; }
.approval-actions button,.approval-actions select { color:var(--hub-text); background:transparent; border:1px solid var(--hub-line); border-radius:10px; padding:7px 13px; cursor:pointer; font:inherit; }
.approval-actions button.allow { background:rgba(190,164,255,.16); border-color:var(--hub-edge); }
.approval-actions :is(button,select):hover:not(:disabled) { border-color:var(--hub-accent); background-color:var(--hub-hover); }
.approval-scope { position:relative; }
.approval-scope select { appearance:none; padding-right:30px; }
.approval-scope option { color:var(--hub-text); background:#1d2440; }
.approval-scope svg { position:absolute; right:10px; top:50%; transform:translateY(-50%); pointer-events:none; }
.approval-actions :disabled { opacity:.55; cursor:default; }
.approval-card .approval-summary { font-family:inherit; font-size:.87rem; }
.approval-targets { display: grid; gap: 6px; max-height: 280px; overflow: auto; }
.approval-target { display: flex; align-items: center; gap: 10px; padding: 8px; cursor: pointer; border: 1px solid #cfb6ff55; border-radius: 8px; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
.approval-target:hover, .approval-target:has(input:checked) { background: #b79ae733; border-color: #cfb6ff; }
.approval-target input { accent-color: #cfb6ff; }
.agent-notice { display: block; margin-top: 6px; color: #ffd9a8; }
.message-usage { display: block; margin-top: 4px; color:var(--hub-muted); font-size:.74rem; }
.jump-latest { position:absolute; display:flex; align-items:center; gap:5px; bottom: 16px; left: 50%; transform: translateX(-50%); border: 1px solid #cfbaff55; background:var(--hub-raised); color: #f2eaff; border-radius: 30px; padding: 10px 18px; box-shadow: 0 6px 24px #0006; cursor: pointer; font-size: 12px; }
.latest-enter-active,.latest-leave-active { transition:opacity .2s,transform .28s var(--hub-ease); }
.latest-enter-from,.latest-leave-to { opacity:0; transform:translate(-50%,10px); }
.latest-leave-active { pointer-events:none; }
.conversation-notice { position: absolute; top: 12px; left: 50%; transform: translateX(-50%); background:var(--hub-raised); border: 1px solid #ffffff25; border-radius: 10px; padding: 8px 14px; color: #e7dff1; font-size: 12px; box-shadow: 0 4px 24px #0004; }
.conversation-notice button { color: #d6bdff; }
.typing-indicator { display: flex; gap: 5px; padding: 10px 0; }
.typing-indicator i { width: 5px; height: 5px; background: #c9b5ed; border-radius: 50%; animation: breathe 1.2s infinite; }
.typing-indicator i:nth-child(2) { animation-delay: .15s; }.typing-indicator i:nth-child(3) { animation-delay: .3s; }
@keyframes breathe { 50% { opacity: .25; transform: translateY(-2px); } }
@media (prefers-reduced-motion: reduce) { .typing-indicator i,.agent-step.is-running .step-mark,.progress-panel[open] > ol,.agent-step details[open] .step-body { animation:none; } }
@media (max-width: 600px) { .message-avatar { width: 26px; height: 26px; }.message-row { gap: 8px; }.message-main { max-width: calc(100% - 34px); }.from-user .message-main { max-width: 85%; } }
</style>
