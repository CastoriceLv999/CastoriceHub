<template>
  <div class="agent-conversation">
    <ChatArea agent-mode v-model:messages="messages" :streaming-msg="streamingMsg" :busy="isProcessing" :can-restore="!!backup"
      @edit-message="editMessage" @regenerate="regenerate" @restore-previous="restorePrevious" @approve="approve" />
    <div class="composer-context">
      <div v-if="skillHints.length" class="command-hints skill-hints" :aria-label="currentLang === 'en-US' ? 'Skills' : '技能'">
        <button v-for="skill in skillHints" :key="skill.name" type="button" :title="skill.description"
          @click="completeCommand(skill.command)"><code>{{ skill.command }}</code> {{ skill.title }}</button>
      </div>
      <div v-else-if="commandHints.length" class="command-hints" :aria-label="t('commands')">
        <button v-for="hint in commandHints" :key="hint.command" type="button" :disabled="!hint.available" @click="completeCommand('/' + hint.command)">
          <code>/{{ hint.command }}</code> {{ hint.label }}<template v-if="!hint.available"> · {{ hint.reason }}</template>
        </button>
      </div>
      <p v-if="!isProcessing && (agentTool === 'team' || /^\/team(?:\s|$)/i.test(draft))" class="team-note">{{ t('teamNote') }}</p>
      <div v-if="refItems.length" class="agent-attachments">
        <div v-for="(item, index) in refItems" :key="item.file_id" class="agent-attachment">
          <button v-if="item.type === 'image'" @click="openPreview(item.url)" :aria-label="item.filename"><img :src="item.url" :alt="item.filename" /></button>
          <span v-else class="agent-document" :title="item.filename"><HubIcon name="file" :size="14" /> {{ item.filename }}</span>
          <button :disabled="isProcessing" @click="removeRef(index)" :aria-label="t('removeAttachment')"><HubIcon name="x" :size="14" /></button>
        </div>
      </div>
      <p v-if="saveError" class="save-warning" role="alert">{{ saveError }}</p>
      <p v-if="notice || uploadError" class="save-warning" role="status">{{ uploadError || notice }}</p>
    </div>
    <ChatInput ref="composer" accept=".pdf,.docx,.xlsx,.xls,.txt,.md,.json,.csv,.py,.js,.ts,.vue,.html,.css,.java,.cpp,.c,.go,.rs,.png,.jpg,.jpeg,.gif,.webp,.bmp" v-model="draft" @send="!externalDisabled && handleSend($event)" @upload="handleUpload" @stop="stop"
      :disabled="externalDisabled" :can-stop="isProcessing" :is-uploading="isUploading" :placeholder="placeholderText">
      <template #tools><slot name="tools" /></template>
    </ChatInput>
  </div>
</template>

<script setup>
import HubIcon from './HubIcon.vue'
import { ref, computed, inject, watch } from 'vue'
import ChatInput from './ChatInput.vue'
import ChatArea from './ChatArea.vue'
import { useConversation } from '../composables/useConversation.js'
import { application, loadApplicationSettings } from '../composables/useApplicationSettings.js'
import { AGENT_TOOL_CHOICES, SLASH_COMMANDS, choiceAvailable, executionPolicy, slashCommandHints, skillCommandHints, choiceIssue, capabilityLabel, customCommands } from '../utils/agentEvents.js'
import { capabilities, refreshCapabilities } from '../composables/useAgentCapabilities.js'

const props = defineProps({
  externalDisabled: Boolean,
  agentTool: { type: String, default: 'auto' }
})

const emit = defineEmits(['session-update', 'busy-change'])

const currentLang = inject('currentLang', ref('zh-CN'))
const preview = inject('imagePreview')

const MAX_IMAGES = 3
const MAX_DOCUMENTS = 10

const i18n = {
  'zh-CN': {
    placeholderAuto: '请遐蝶帮你完成任务，输入 / 选择工具…',
    placeholderBrowser: '请先打开 VS Code，再输入“用内置浏览器打开 https://example.org”。确认后会在 VS Code 中打开……',
    placeholderDefault_browser: '输入网址或要找的网页，确认链接后用系统默认浏览器打开……',
    placeholderPlaywright: '提供完整 HTTPS 链接。临时浏览器可读取页面或点击指定链接，每次操作单独确认……',
    placeholderWindows: '例如，查看显示器分辨率、列出可见窗口或切换到指定窗口……',
    placeholderFilesystem: '输入文件完整路径，查看属性或读取 UTF-8 日志的最后几行……',
    placeholderOffice: '输入 Word、Excel 或 PowerPoint 文件完整路径，提取文档内容……',
    placeholderGit: '输入可信本地仓库的完整路径，查看最近提交或本地分支……',
    placeholderDesktop: '输入要启动或退出的应用名称，或要打开的文件夹名称……',
    placeholderPython: '在本机隔离运行 Python，例如计算一组数的标准差。无法直接访问本机文件、网络或第三方包……',
    placeholderTeam: '每行一个独立子任务，最多 6 个。Shift + Enter 换行，Castorice 负责汇总……',
    teamNote: '写一个复杂目标可自动分工。也可每行指定一项独立任务，最多 6 项。文件夹位置写一次即可，成员共享本次获准的只读范围。',
    placeholderHost: '例如，用 Java 编写并运行一个排序程序。本机代码可读写文件、联网，每次运行前请审核……',
    placeholderSearch: '输入搜索关键词，例如：杭州明天天气……',
    placeholderWeb_extract: '输入需要读取的网页或主题，例如：阿里云百炼代码解释器文档……',
    placeholderCode: '输入编程或计算需求，例如：用 Python 绘制正弦曲线并解释原理……',
    placeholderChart: '给出数据并说明要画什么，例如：把这四个季度的营收画成柱状图……',
    placeholderSearch_image: '描述想找的图片，例如：适合做 PPT 封面的科技感背景图……',
    placeholderImage_search: '上传参考图并描述需求，例如：找与这张图相似风格的风景图……',
    placeholderDocuments: '上传文档后提问，例如：这份报告的主要结论是什么？',
    placeholderFiles: '询问本机上的文件，例如：找出 D:\\资料 中最新的报告并总结要点。未授权的位置会先请你确认……',
    placeholderImage_gen: '描述想生成的图片，例如：月光下的紫色蝴蝶花海……',
    placeholderVideo_gen: '描述想生成的视频，例如：蝴蝶飞过花海的 5 秒镜头……',
    placeholderBusy: '回复进行中：现在发送的消息会在下一步前交给模型',
    removeAttachment: '移除附件',
    commands: '命令',
    offline: '完全离线不可用', needsCloud: '需要云端＋本地模式',
    tooManyImages: `图片最多 ${MAX_IMAGES} 张`,
    tooManyDocuments: `文档最多 ${MAX_DOCUMENTS} 个`,
    noVideo: 'Agent 暂不支持视频附件',
    uploadFailed: '上传失败：'
  },
  'en-US': {
    placeholderAuto: 'Give Castorice a task or type / to choose a tool…',
    placeholderBrowser: 'Start VS Code first, then ask to open https://example.org in the integrated browser…',
    placeholderDefault_browser: 'Enter a URL or page to find, then confirm the link to open it in your default browser…',
    placeholderPlaywright: 'Provide an HTTPS URL to read or interact with in a temporary browser…',
    placeholderWindows: 'Check displays, list windows, or bring a window to the foreground…',
    placeholderFilesystem: 'Provide a full file path to check metadata or read the last lines of a UTF-8 log…',
    placeholderOffice: 'Provide a full path to extract a Word, Excel or PowerPoint document…',
    placeholderGit: 'Provide a trusted local repository path to list recent commits or local branches…',
    placeholderDesktop: 'Name an app to launch or quit, or a folder to open…',
    placeholderSearch: 'Enter search keywords, e.g. weather in Hangzhou tomorrow…',
    placeholderWeb_extract: 'Enter a web page or topic to read, e.g. Bailian code interpreter docs…',
    placeholderPython: 'Run Python locally in isolation. No host files, network or third-party packages…',
    placeholderTeam: 'Up to 6 independent tasks, one per line. Shift + Enter adds a line. Castorice summarizes…',
    teamNote: 'Enter a complex goal for automatic planning or up to 6 independent tasks, one per line. Name a folder once to share approved read-only access.',
    placeholderHost: 'Try “Write and run a Java sorting program”. Review each run with file and network access…',
    placeholderCode: 'Enter coding or calculation needs, e.g. plot a sine wave in Python…',
    placeholderChart: 'Give the numbers and say what to chart, e.g. these four quarterly revenues as bars…',
    placeholderSearch_image: 'Describe the image you want, e.g. tech background for a PPT cover…',
    placeholderImage_search: 'Upload a reference image and describe, e.g. find similar landscape photos…',
    placeholderDocuments: 'Upload a document and ask, e.g. what are the main conclusions of this report?',
    placeholderFiles: 'Ask about files on this computer, e.g. summarize the newest report in D:\\Reports. Folders not granted in Settings need your approval…',
    placeholderImage_gen: 'Describe the image to generate, e.g. purple butterflies over a moonlit flower sea…',
    placeholderVideo_gen: 'Describe the video to generate, e.g. a 5-second shot of butterflies over flowers…',
    placeholderBusy: 'A reply is running: a message sent now reaches the model before its next step',
    removeAttachment: 'Remove attachment',
    commands: 'Commands',
    offline: 'unavailable offline', needsCloud: 'needs hybrid mode',
    tooManyImages: `Up to ${MAX_IMAGES} images`,
    tooManyDocuments: `Up to ${MAX_DOCUMENTS} documents`,
    noVideo: 'The agent does not accept video attachments yet',
    uploadFailed: 'Upload failed: '
  }
}

const t = (key) => i18n[currentLang.value]?.[key] || i18n['zh-CN'][key]

const placeholderText = computed(() => {
  if (isProcessing.value) return t('placeholderBusy')
  const key = `placeholder${props.agentTool.charAt(0).toUpperCase() + props.agentTool.slice(1)}`
  return i18n[currentLang.value]?.[key] || i18n['zh-CN'][key] || t('placeholderAuto')
})

// ==================== 核心状态 ====================
const {
  messages, attachments: refItems, draft, backup, streamingMsg, isBusy: isProcessing, saveError, notice,
  send: handleSend, decide, editMessage, regenerate, restorePrevious, loadSession, clear: clearSession, stop
} = useConversation({ storageKey: 'castorice_active_agent_v1', agent: true,
  onMcpInstalled: () => refreshCapabilities(currentLang.value),
  settings: () => ({ tool: props.agentTool, language: currentLang.value, localAgent: executionPolicy(application.config), capabilities: capabilities.data }) })
const isUploading = ref(false)
const uploadError = ref('')

const skillHints = computed(() => skillCommandHints(draft.value, props.agentTool, capabilities.data))

// Typing "/" lists the slash commands; each chooses the tool for that message.
const commandHints = computed(() => slashCommandHints(draft.value).map(command => {
  const choice = AGENT_TOOL_CHOICES.find(item => item[0] === SLASH_COMMANDS[command])
  const policy = executionPolicy(application.config)
  const reason = choiceIssue(choice[0], capabilities.data)
  return { command, label: choice[currentLang.value === 'en-US' ? 2 : 1],
    available: choiceAvailable(choice[0], policy, capabilities.data),
    reason: reason ? capabilityLabel(reason, currentLang.value) : t(policy === 'offline' ? 'offline' : 'needsCloud') }
}).concat(customCommands(draft.value, capabilities.data).map(({ command, choice }) => {
  const reason = choiceIssue(choice, capabilities.data)
  return { command, label: currentLang.value === 'en-US' ? 'Custom MCP' : '自定义 MCP',
    available: !reason, reason: reason ? capabilityLabel(reason, currentLang.value) : '' }
})))

// "Always allow" saved a folder in the settings before answering; reload them so the settings page shows it.
async function approve({ approvalId, approved, scope, targetIndex }) {
  if (await decide(approvalId, approved, scope, targetIndex) === 'always') loadApplicationSettings()
}

const openPreview = url => preview?.value?.open?.(url)
watch(() => messages.value.slice(), value => emit('session-update', { messages: value, lastTool: value.findLast(message => message.role === 'user')?.agentTool || props.agentTool }), { immediate: true })
watch(() => isProcessing.value || isUploading.value, value => emit('busy-change', value))

// ==================== 文件上传 ====================
// Images go to the model with the question; documents can be searched by the agent for the rest of the conversation.
const handleUpload = async (files) => {
  uploadError.value = ''
  isUploading.value = true
  try {
    for (const file of files) {
      const formData = new FormData()
      formData.append('file', file)
      try {
        const res = await fetch('/api/upload', { method: 'POST', body: formData })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${res.status}`)
        const count = type => refItems.value.filter(item => item.type === type).length
        if (data.type === 'video') uploadError.value = t('noVideo')
        else if (data.type === 'image' && count('image') >= MAX_IMAGES) uploadError.value = t('tooManyImages')
        else if (data.type === 'text' && count('text') >= MAX_DOCUMENTS) uploadError.value = t('tooManyDocuments')
        else refItems.value.push(data)
      } catch (e) {
        uploadError.value = t('uploadFailed') + e.message
      }
    }
  } finally {
    isUploading.value = false
  }
}

const removeRef = (idx) => {
  refItems.value.splice(idx, 1)
}

const composer = ref(null)
const focus = () => composer.value?.focus()
function completeCommand(command) {
  draft.value = command + ' '
  focus()
}
defineExpose({ loadSession, clearSession, focus })
</script>

<style scoped>
.agent-conversation { display:flex; flex-direction:column; flex:1; min-width:0; min-height:0; }
.composer-context {
  flex:none; display:grid; gap:6px; width:min(100%,880px); margin-inline:auto;
  max-height:min(170px,24vh); overflow:auto; overscroll-behavior:contain;
  color:var(--hub-muted); font-size:.85rem;
}
.composer-context > :last-child { margin-bottom:8px; }
.command-hints,.agent-attachments { display:flex; flex-wrap:wrap; gap:6px; }
.command-hints button,.agent-attachment {
  display:flex; align-items:center; gap:7px; border:1px solid var(--hub-line); border-radius:11px;
  padding:5px 10px; color:var(--hub-text); font-size:inherit; background:var(--hub-surface);
}
.command-hints button { cursor:pointer; text-align:start; }
.command-hints button:hover:not(:disabled) { border-color:var(--hub-edge); background:var(--hub-raised); }
.command-hints button:disabled { color:var(--hub-muted); cursor:not-allowed; }
.command-hints code { color:var(--hub-accent); }
.team-note,.save-warning { margin:0; padding:3px 6px; line-height:1.5; overflow-wrap:anywhere; }
.save-warning { color:var(--hub-warn); }
.agent-attachment { padding:4px; }
.agent-attachment button { display:grid; place-items:center; padding:4px; border:0; background:transparent; color:inherit; cursor:pointer; }
.agent-attachment img { width:42px; height:36px; object-fit:cover; border-radius:6px; }
.agent-document { max-width:200px; padding:0 6px; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
</style>
