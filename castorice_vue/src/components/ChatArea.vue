<template>
  <section class="conversation-shell" :aria-label="label('对话', 'Conversation')">
    <div v-if="canRestore" class="rewrite-notice" role="status">
      <span>{{ label('已从选定问题重新回答，原对话仍可恢复。', 'Conversation rewritten from the selected question. The previous version can be restored.') }}</span>
      <button :disabled="busy" @click="emit('restore-previous')">{{ label('恢复改写前对话', 'Restore previous conversation') }}</button>
    </div>
    <div ref="scrollRef" class="conversation-scroll" tabindex="0" @scroll="onScroll" @wheel.passive="onWheel" @touchstart.passive="followLatest = false" @keydown="onKeyScroll">
      <div ref="contentRef" class="conversation-messages" :class="{ 'is-empty': !messages.length && !streamingMsg }">
        <div v-if="!messages.length && !streamingMsg" class="conversation-empty">
          <span class="empty-star">✦</span>
          <h2>{{ label('从一个想法开始', 'Start with an idea') }}</h2>
          <p>{{ label('提个问题，分享文件，或者一起写一段代码。', 'Ask a question, share a file, or write some code together.') }}</p>
        </div>
        <article v-for="(msg, index) in visibleMessages" :key="messageKey(msg)" class="message-row" :class="{ 'from-user': msg.role === 'user', 'is-error': msg.isError || msg.isAgentError }">
          <span v-if="msg.role !== 'user' && agentMode && (!assistantAvatar || missingLeader)" class="message-avatar leader-initial" :aria-label="assistantName">{{ assistantName.slice(0,1) }}</span>
          <img v-else class="message-avatar" :src="msg.role === 'user' ? appearance.user_avatar || '/avatars/dania.png' : assistantAvatar" :style="{borderRadius:appearance.avatar_shape==='rounded'?'12px':'50%'}" :alt="msg.role === 'user' ? appearance.user_name : assistantName" @error="fallbackAvatar" />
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
            <ol v-if="msg.steps?.length" class="agent-steps" :class="{ 'team-grid': msg.steps.some(s => s.tool === 'subtask') }" :aria-label="label('执行步骤', 'Steps')">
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
            <ApprovalGroup v-if="msg.approvals?.length">
              <div v-for="approval in pendingApprovals(msg)" :key="approval.id" class="approval-card" role="group" :aria-label="label('需要你的确认', 'Approval needed')">
                <strong v-if="approval.tool === 'cloud_inference'">{{ label('确认本轮云端推理', 'Review cloud inference') }}</strong>
                <strong v-else-if="approval.tool === 'cloud_export'">{{ label('确认向云端发送本机工具结果', 'Share local result with cloud provider') }}</strong>
                <strong v-else>{{ label('需要你的确认：', 'Approval needed: ') }}{{ toolTitle(approval.tool, lang) }}</strong>
                <template v-if="approval.tool === 'run_host_code'">
                  <p class="host-warning">{{ codeReview(approval.summary).warning }}</p>
                  <pre class="host-source" dir="ltr" tabindex="0">{{ codeReview(approval.summary).source }}</pre>
                </template>
                <pre v-else>{{ pretty(parsed(approval.summary)) }}</pre>
                <div v-if="approval.targets?.length" class="approval-targets">
                  <label v-for="(target, index) in approval.targets" :key="index" class="approval-target">
                    <input v-model="approval.targetIndex" type="radio" :name="'approval-' + approval.id" :value="index" :disabled="approval.state !== 'pending'" />
                    <span>{{ target }}</span>
                  </label>
                </div>
                <p v-if="approval.choices?.includes('always') && approval.choices.includes('once')">
                  {{ label('“始终允许”只记住这个目标。可在设置 → 数据与隐私中撤销。', 'Always allow remembers this target. Revoke it in Settings → Data and privacy.') }}
                </p>
                <p v-if="approval.cost">{{ label('预计费用约 ', 'Estimated cost: about ') }}{{ formatCost(approval.cost.amount, approval.cost.currency, lang) }}{{ label('（估算，按设置中的费用上限检查）', ' (estimate; checked against the cost caps in Settings)') }}</p>
                <p v-if="approval.error" class="approval-error" role="alert">{{ approval.error }}</p>
                <div class="approval-actions">
                  <template v-if="approval.choices?.length">
                    <button v-if="approval.choices.includes('always')" type="button" :disabled="!canApprove(approval)" @click="accept(approval, 'always')">{{ label('始终允许', 'Always allow') }}</button>
                    <button v-if="approval.choices.includes('once')" type="button" :disabled="!canApprove(approval)" @click="accept(approval, 'once')">{{ approval.tool === 'mcp_install' ? label('安装并继续', 'Install and continue') : approval.tool === 'mcp_activate' ? label('仅本轮加载', 'Load for this turn') : label('仅本次', 'Allow once') }}</button>
                    <button v-if="approval.choices.includes('session')" type="button" :disabled="!canApprove(approval)" @click="accept(approval, 'session')">{{ label('仅本次会话允许', 'Allow for this session') }}</button>
                  </template>
                  <button v-else type="button" :disabled="!canApprove(approval)" @click="accept(approval)">{{ label('批准', 'Approve') }}</button>
                  <button type="button" :disabled="approval.state !== 'pending'" @click="emit('approve', { approvalId: approval.id, approved: false })">{{ label('拒绝', 'Decline') }}</button>
                </div>
              </div>
            </ApprovalGroup>
            <div class="message-surface">
              <form v-if="editingMessage === msg" class="message-editor" @submit.prevent="saveEdit(index)">
                <textarea v-model="editText" :aria-label="label('编辑问题', 'Edit question')" rows="4" @keydown.esc.prevent="editingMessage = null"></textarea>
                <div v-if="editFiles.length" class="edit-files"><span v-for="(file, fileIndex) in editFiles" :key="file.file_id">{{ file.filename }} <button type="button" @click="editFiles.splice(fileIndex, 1)" :aria-label="label('移除附件', 'Remove attachment')">×</button></span></div>
                <p>{{ label('保存后将从这个问题重新回答，后续对话会被替换；可以恢复改写前的对话。', 'Saving regenerates from this question and replaces later turns. You can restore the previous conversation.') }}</p>
                <div><button type="button" @click="editingMessage = null">{{ label('取消', 'Cancel') }}</button><button type="submit" :disabled="busy || !editText.trim()">{{ label('保存并重新生成', 'Save and regenerate') }}</button></div>
              </form>
              <MessageContent v-else-if="msg.content" :text="msg.content" :citations="msg.citations || []" @cite="id => openCitation(msg, id)" />
              <div v-else-if="msg === streamingMsg" class="typing-indicator" role="status" :aria-label="label('正在等待回复', 'Waiting for a reply')"><i></i><i></i><i></i></div>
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
              <button type="button" @click="copyMessage(msg)" :aria-label="label('复制消息', 'Copy message')">{{ copied === msg ? label('✓ 已复制', '✓ Copied') : label('复制', 'Copy') }}</button>
              <button type="button" :disabled="busy" @click="deleteMessage(index)" :aria-label="label('删除消息', 'Delete message')">{{ label('删除', 'Delete') }}</button>
              <button v-if="msg.role === 'user'" type="button" :disabled="busy" @click="startEdit(msg)">{{ label('编辑', 'Edit') }}</button>
              <button v-else-if="hasQuestion(index)" type="button" :disabled="busy" @click="emit('regenerate', index)">{{ label(msg.isError || msg.isAgentError ? '重试' : '重新生成', msg.isError || msg.isAgentError ? 'Retry' : 'Regenerate') }}</button>
            </div>
          </div>
        </article>
      </div>
    </div>
    <button v-if="!followLatest && messages.length" class="jump-latest" @click="jumpToLatest">↓ {{ label('回到最新', 'Jump to latest') }}</button>
    <CitationViewer :citation="openedCitation" @close="openedCitation = null" />
    <div v-if="undoState || copyError" class="conversation-notice" role="status">
      <template v-if="undoState">{{ label('消息已删除', 'Message deleted') }} <button :disabled="busy" @click="undoDelete">{{ label('撤销', 'Undo') }}</button></template>
      <template v-else>{{ label('复制失败，请选中文字手动复制', 'Copy failed. Select the text to copy manually.') }}</template>
    </div>
  </section>
</template>

<script setup>
import ApprovalGroup from './ApprovalGroup.vue'
import { computed, inject, ref, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import MessageContent from './MessageContent.vue'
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
const props = defineProps({ messages: { type: Array, default: () => [] }, streamingMsg: Object, busy: Boolean, canRestore: Boolean, agentMode: Boolean })
const leader = computed(() => actor(capabilities.data?.team_profiles, 'castorice', 'Castorice'))
const assistantName = computed(() => props.agentMode ? leader.value.name : appearance.value.assistant_name)
const assistantAvatar = computed(() => props.agentMode ? leader.value.avatar : appearance.value.assistant_avatar || '/avatars/Castorice.gif')
const missingLeader = ref(false)
watch(assistantAvatar, () => { missingLeader.value = false })
function fallbackAvatar(event) {
  if (props.agentMode && event.target.getAttribute('src') === assistantAvatar.value) missingLeader.value = true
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
const preview = inject('imagePreview')
const openPreview = url => preview?.value?.open?.(url)
const safeLink = url => /^https?:\/\//i.test(url || '')
// A document citation opens in CitationViewer: the PDF page with the passage marked, or the passage.
const openedCitation = ref(null)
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
const canApprove = approval => approval.state === 'pending' && (!approval.targets?.length || Number.isInteger(approval.targetIndex))
function accept(approval, scope) {
  emit('approve', { approvalId: approval.id, approved: true, scope, targetIndex: approval.targetIndex })
}
function parsed(text) { try { return JSON.parse(text) } catch { return text } }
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
  if (!element) return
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
    if (!followLatest.value || !scrollRef.value) return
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
  } catch { copyError.value = true }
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
  scheduleScroll()
})
onBeforeUnmount(() => { resizeObserver?.disconnect(); cancelAnimationFrame(frame); clearTimeout(copyTimer); clearTimeout(undoTimer) })
defineExpose({ jumpToLatest })
</script>

<style scoped>
.leader-initial { display:grid; place-items:center; border-radius:50%; background:#9373da45; font-weight:600; }
.conversation-shell { position: relative; min-width: 0; border: 1px solid #ffffff16; border-radius: 20px; background: rgba(10, 10, 30, var(--chat-alpha, .1)); backdrop-filter: blur(12px); overflow: hidden; }
.rewrite-notice { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; padding: 10px 16px; border-bottom: 1px solid #ffffff16; color: #d2c3e8; font-size: 12px; }
.rewrite-notice button, .message-editor button { color: #e2d1ff; background: #b79ae71a; border: 1px solid #b79ae740; border-radius: 7px; padding: 6px 10px; cursor: pointer; }
.message-editor textarea { width: 100%; resize: vertical; min-height: 80px; background: #121026ba; border: 1px solid #b79ae766; border-radius: 8px; color: white; font: inherit; padding: 10px; }
.message-editor p, .message-state { color: #bfb1d1; font-size: 12px; line-height: 1.6; }
.message-editor > div { display: flex; justify-content: flex-end; gap: 8px; }
.message-editor .edit-files { flex-wrap: wrap; justify-content: flex-start; margin-top: 8px; font-size: 12px; }
.conversation-scroll { max-height: 400px; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; scrollbar-width: thin; scrollbar-color: #b6a2dc66 transparent; }
.conversation-scroll:focus-visible { outline: 2px solid #c7b0ff; outline-offset: -3px; }
.conversation-messages { padding: 28px clamp(14px, 3vw, 36px) 40px; display: flex; flex-direction: column; gap: 28px; }
.conversation-messages.is-empty { padding: 16px; }
.conversation-empty { text-align: center; margin: auto; padding: 12px 10px; color: #c0bbd4; }
.empty-star { color: #c7b0ff; font-size: 24px; }
.conversation-empty h2 { font-size: 16px; font-weight: 500; margin: 8px 0; color: #f1eafd; }
.conversation-empty p { font-size: 14px; line-height: 1.7; }
.message-row { display: flex; align-items: flex-start; gap: 12px; min-width: 0; }
.message-avatar { width: 34px; height: 34px; border-radius: 50%; object-fit: cover; border: 1px solid #ffffff30; flex-shrink: 0; }
.message-main { min-width: 0; max-width: min(92%, 880px); flex: 1; }
.message-author { color: #ccc5de; font-size: 12px; margin: 0 0 8px; display: flex; gap: 12px; align-items: center; }
.live-label { color: #c7b0ff; font-size: 11px; }
.skill-matches { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 5px 0 9px; color: #d7c9ed; font-size: 12px; }
.skill-matches span { padding: 2px 8px; border-radius: 12px; border: 1px solid #dfcfff40; background: #3c226759; color: #f4ebff; }
.tool-needs, .tool-need { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.tool-needs { justify-content: space-between; width: 100%; padding: 8px 0; }
.tool-need span { font-size: 13px; color: #ffdbaf; }
.tool-needs button { border: 1px solid #ddd0ff66; padding: 5px 11px; border-radius: 12px; color: inherit; background: #53407060; cursor: pointer; }
.tool-needs button:disabled { opacity: .55; }
.command-label { padding: 0 6px; border-radius: 6px; background: #2a2150; color: #d9c8ff; font-family: ui-monospace, Consolas, monospace; font-size: 11px; }
.message-surface { color: #f2f0f9; font-size: 15px; padding: 6px 0; min-width: 0; }
.from-user { flex-direction: row-reverse; }
.from-user .message-main { flex: 0 1 auto; max-width: 80%; }
.from-user .message-author, .from-user .message-actions { justify-content: flex-end; }
.from-user .message-surface { border: 1px solid #b6a0e138; background: #a78bda1f; border-radius: 16px 4px 16px 16px; padding: 12px 16px; }
.message-actions { display: flex; gap: 6px; padding-top: 8px; }
.message-actions button, .conversation-notice button { background: transparent; border: 0; color: #aaa3bd; font: inherit; font-size: 12px; border-radius: 6px; padding: 5px 8px; cursor: pointer; }
.message-actions button:hover, .message-actions button:focus-visible { color: #f2e9ff; background: #ffffff12; }
button:focus-visible, summary:focus-visible { outline: 2px solid #c7b0ff; outline-offset: 2px; }
button:disabled { opacity: .35; cursor: not-allowed; }
.reasoning-panel { border-left: 2px solid #b6a0e144; padding: 6px 12px; margin: 6px 0 12px; color: #b9b1cb; font-size: 13px; }
.reasoning-panel summary { cursor: pointer; padding: 5px 0; }
.tool-label { display: flex; flex-wrap: wrap; gap: 8px; color: #c2b3e0; font-size: 12px; margin-bottom: 6px; }
.is-error .message-surface { color: #ffd0cc; border-left: 2px solid #d98d88; padding-left: 12px; }
.message-images { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; margin-top: 12px; }
.message-images button { background: #ffffff08; border: 1px solid #ffffff18; border-radius: 10px; overflow: hidden; color: #d4ccdf; cursor: pointer; text-align: left; }
.message-images img { display: block; width: 100%; height: 150px; object-fit: cover; }
.message-images span { display: block; padding: 8px; font-size: 12px; }
.message-files { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.message-files button { background: none; border: 0; cursor: pointer; }
.message-files img { width: 80px; height: 70px; object-fit: cover; border-radius: 8px; }
.message-files span { font-size: 12px; color: #c9c3d6; }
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
.conversation-scroll:has(.team-grid) { max-height: clamp(400px, 58vh, 720px); }
.agent-step summary { display: flex; gap: 8px; align-items: baseline; cursor: pointer; color: #cfc4e6; font-size: 13px; padding: 3px 0; }
.agent-step .step-mark { width: 14px; text-align: center; color: #c7b0ff; }
.agent-step.is-failed .step-mark, .agent-step.is-failed .step-summary { color: #ffb4ad; }
.agent-step.is-declined .step-mark, .agent-step.is-cancelled .step-mark { color: #aaa3bd; }
.agent-step.is-running .step-mark { animation: breathe 1.2s infinite; }
.step-title { color: #eee6fb; }
.step-summary { color: #b9b1cb; font-size: 12px; }
.step-body { padding: 4px 0 6px 22px; color: #c9c1da; font-size: 12px; }
.step-body h5 { margin: 6px 0 2px; font-size: 12px; font-weight: 500; color: #ddd3ef; }
.step-body pre, .approval-card pre { margin: 0; max-height: 220px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; background: #111322; border-radius: 8px; padding: 8px 10px; font: 12px/1.6 Consolas, monospace; }
.agent-step progress { display: block; width: calc(100% - 22px); height: 4px; margin: 2px 0 4px 22px; accent-color: #c7b0ff; }
.approval-card { margin: 8px 0 12px; padding: 12px 14px; border: 1px solid #cfb6ff66; border-radius: 12px; background: #2a2142cc; color: #eee6fb; font-size: 13px; display: flex; flex-direction: column; gap: 8px; }
.approval-card p { margin: 0; color: #d9cfee; }
.approval-card .host-warning { color: #ffdfac; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
.approval-card .host-source { max-height: 38vh; font-size: 13px; tab-size: 4; unicode-bidi: isolate; }
.approval-card .approval-error { color: #ffb4ad; }
.approval-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.approval-actions button { border: 1px solid #cfb6ff66; background: #b79ae72a; color: #f2eaff; border-radius: 8px; padding: 6px 14px; cursor: pointer; }
.approval-actions button:last-child { background: transparent; }
.approval-actions button:disabled { opacity: .5; cursor: default; }
.approval-targets { display: grid; gap: 6px; max-height: 280px; overflow: auto; }
.approval-target { display: flex; align-items: center; gap: 10px; padding: 8px; cursor: pointer; border: 1px solid #cfb6ff55; border-radius: 8px; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
.approval-target:hover, .approval-target:has(input:checked) { background: #b79ae733; border-color: #cfb6ff; }
.approval-target input { accent-color: #cfb6ff; }
.agent-notice { display: block; margin-top: 6px; color: #ffd9a8; }
.message-usage { display: block; margin-top: 4px; color: #8f88a3; font-size: 11px; }
.jump-latest { position: absolute; bottom: 16px; left: 50%; transform: translateX(-50%); border: 1px solid #cfbaff55; background: #29223e; color: #f2eaff; border-radius: 30px; padding: 10px 18px; box-shadow: 0 6px 24px #0006; cursor: pointer; font-size: 12px; }
.conversation-notice { position: absolute; top: 12px; left: 50%; transform: translateX(-50%); background: #30283f; border: 1px solid #ffffff25; border-radius: 10px; padding: 8px 14px; color: #e7dff1; font-size: 12px; box-shadow: 0 4px 24px #0004; }
.conversation-notice button { color: #d6bdff; }
.typing-indicator { display: flex; gap: 5px; padding: 10px 0; }
.typing-indicator i { width: 5px; height: 5px; background: #c9b5ed; border-radius: 50%; animation: breathe 1.2s infinite; }
.typing-indicator i:nth-child(2) { animation-delay: .15s; }.typing-indicator i:nth-child(3) { animation-delay: .3s; }
@keyframes breathe { 50% { opacity: .25; transform: translateY(-2px); } }
@media (prefers-reduced-motion: reduce) { .typing-indicator i { animation: none; } }
@media (max-width: 600px) { .message-avatar { width: 26px; height: 26px; }.message-row { gap: 8px; }.message-main { max-width: calc(100% - 34px); }.from-user .message-main { max-width: 85%; }.message-surface { font-size: 14px; } }
</style>
