// Agent event protocol v1 (castorice_backend/agent/events.py), served by POST /api/v1/agent.
// Each Server-Sent Event carries one typed event; applyAgentEvent folds them into the reply
// message that the conversation shows and saves.
import { decodeChart } from './chart.js'

// The tool menu on the Agent page -> tool names for the request (null: the agent chooses).
export const AGENT_TOOLS = Object.freeze({
  auto: null,
  team: ['run_python', 'list_folder', 'read_file'],
  search: ['web_search'],
  web_extract: ['web_extract'],
  code: ['run_code'],
  python: ['run_python'],
  host: ['run_host_code'],
  chart: ['create_chart'],
  search_image: ['search_images'],
  image_search: ['find_similar_image'],
  documents: ['search_documents'],
  files: ['list_folder', 'read_file'],
  desktop: ['search_apps', 'launch_app', 'open_folder', 'close_app'],
  default_browser: ['open_url', 'web_search', 'web_extract'],
  browser: ['open_in_app_browser', 'web_search', 'web_extract'],
  playwright: ['mcp_read', 'mcp_refresh', 'mcp_click', 'mcp_browser'],
  windows: ['mcp_displays', 'mcp_desktop', 'mcp_switch'],
  filesystem: ['mcp_file_info', 'mcp_file_tail'],
  office: ['mcp_office'],
  git: ['mcp_git_log', 'mcp_git_branches'],
  image_gen: ['generate_image'],
  video_gen: ['generate_video'],
})

// Choices whose tools run on DashScope's servers, inside a DashScope model's response. An Agent on a
// local (Ollama) model cannot use them. Web search and page reading work with every Agent model: they
// send the work to the DashScope model chosen as "联网搜索" in the settings.
export const CLOUD_ONLY_CHOICES = Object.freeze(['code', 'search_image', 'image_search'])

export const AGENT_TOOL_CHOICES = Object.freeze([
  ['auto', '智能选择', 'Auto'], ['team', '团队协作', 'Team'], ['search', '联网搜索', 'Web search'], ['web_extract', '网页读取', 'Read web pages'],
  ['python', '隔离 Python（本地）', 'Sandboxed Python (local)'], ['host', '本机执行（需确认）', 'Host execution (approval)'],
  ['code', '云端代码解释器', 'Cloud interpreter'], ['chart', '绘制图表', 'Chart'], ['search_image', '文字搜图', 'Image search'], ['image_search', '以图搜图', 'Similar images'],
  ['documents', '文档检索', 'Documents'], ['files', '本机文件', 'My files'], ['desktop', '桌面应用', 'Desktop apps'],
  ['default_browser', '系统默认浏览器', 'Default browser'], ['browser', 'VS Code 内置浏览器', 'VS Code browser'],
  ['playwright', 'Playwright MCP · 网页操作', 'Playwright MCP · Web'],
  ['windows', 'Windows-MCP · 窗口操作', 'Windows-MCP · Windows'],
  ['filesystem', 'Filesystem · 文件信息与日志', 'Filesystem · Metadata and logs'],
  ['office', 'MarkItDown · Office 文档', 'MarkItDown · Office documents'],
  ['git', 'Git · 提交与分支', 'Git · History and branches'],
  ['image_gen', '生成图片', 'Generate images'],
  ['video_gen', '生成视频', 'Generate a video'],
])

const TOOL_TITLES = {
  route_tools: ['智能选择', 'Tool selection'],
  mcp_install: ['安装扩展工具', 'Install extension'], mcp_activate: ['本轮加载工具', 'Load tools for this turn'],
  plan: ['任务规划', 'Planning'], dependency: ['前置任务', 'Prerequisite'],
  replan: ['调整任务', 'Replanning'],
  cloud_review: ['云端复核', 'Cloud review'], cloud_tool: ['百炼工具', 'DashScope tool'],
  run_python: ['隔离 Python（本地）', 'Sandboxed Python (local)'], run_host_code: ['本机执行', 'Host execution'],
  web_search: ['联网搜索', 'Web search'], web_extract: ['网页读取', 'Web page reading'], run_code: ['代码运行', 'Code execution'],
  search_images: ['图片搜索', 'Image search'], find_similar_image: ['以图搜图', 'Similar image search'],
  search_documents: ['文档检索', 'Document search'], ocr_image: ['图片文字识别', 'Image text recognition'],
  generate_image: ['图片生成', 'Image generation'], generate_video: ['视频生成', 'Video generation'],
  create_chart: ['图表绘制', 'Chart'], list_folder: ['文件夹浏览', 'Folder listing'], read_file: ['文件读取', 'File reading'],
  search_apps: ['查找应用', 'Find apps'], launch_app: ['启动应用', 'Launch app'], open_folder: ['打开文件夹', 'Open folder'],
  close_app: ['退出应用', 'Quit app'],
  open_url: ['用默认浏览器打开', 'Open in default browser'],
  open_in_app_browser: ['在 VS Code 内置浏览器中打开', 'Open in VS Code browser'],
  mcp_browser: ['可见浏览器与播放', 'Visible browser and playback'],
  mcp_read: ['浏览器读取网页', 'Read in browser'], mcp_refresh: ['更新页面快照', 'Refresh page snapshot'],
  mcp_click: ['点击网页控件', 'Click page control'], mcp_displays: ['显示器信息', 'Display information'],
  mcp_desktop: ['桌面窗口概览', 'Window overview'], mcp_switch: ['切换桌面窗口', 'Switch window'],
  mcp_file_info: ['文件属性', 'File information'], mcp_file_tail: ['读取文件末尾', 'Read file tail'],
  mcp_office: ['提取 Office 文档', 'Extract Office document'],
  mcp_git_log: ['查看 Git 提交', 'Git history'], mcp_git_branches: ['查看 Git 分支', 'Git branches'],
}

const MAX_SAVED_OUTPUT = 4000

// Slash commands choose the tool for one message on the Agent page: "/search weather in Hangzhou tomorrow".
export const SLASH_COMMANDS = Object.freeze({
  search: 'search', image: 'image_gen', video: 'video_gen', code: 'code', python: 'python', host: 'host',
  team: 'team', playwright: 'playwright', windows: 'windows', filesystem: 'filesystem', office: 'office', git: 'git',
})

const MEMBERS = ['Castorice', 'Hyacine', 'Cyrene', 'Denia', 'Denia·Dark', 'Robin', 'Evernight']
export const teamAvatar = name => MEMBERS.includes(name) ? '/avatars/team/' + encodeURIComponent(name) + '.gif' : ''
const keepDetails = tool => isLocalCode(tool) || tool === 'subtask'

// Preserve the complete approval separately from the shorter search/history previews.
export function codeReview(summary) {
  const split = summary.indexOf('\n\n')
  return split < 0 ? { warning: '', source: summary } : { warning: summary.slice(0, split), source: summary.slice(split + 2) }
}

export const isLocalCode = tool => tool === 'run_python' || tool === 'run_host_code'

// "/search some text" -> { command: 'search', choice: 'search', text: 'some text' }; null when the text does not
// start with a command (a path such as "/home/notes.txt" does not).
export function parseSlashCommand(text) {
  const match = /^\/([a-z]+)(?:\s+([\s\S]*))?$/i.exec(String(text ?? '').trim())
  const command = match?.[1].toLowerCase()
  if (command === 'mcp') {
    const parts = /^([a-z][a-z0-9-]{0,15})\s+([\s\S]+)$/.exec(match[2] || '')
    return parts ? { command: 'mcp ' + parts[1], choice: 'custom:' + parts[1], text: parts[2].trim() }
      : { command: 'mcp', choice: 'custom:', text: '' }
  }
  if (!command || !Object.hasOwn(SLASH_COMMANDS, command)) return null
  return { command, choice: SLASH_COMMANDS[command], text: (match[2] ?? '').trim() }
}

// While the first word is typed, the commands it could become: "/se" -> ['search'], "/" -> all of them.
export function slashCommandHints(text) {
  const match = /^\/([a-z]*)$/i.exec(String(text ?? ''))
  return match ? Object.keys(SLASH_COMMANDS).filter(command => command.startsWith(match[1].toLowerCase())) : []
}

export function customCommands(text, snapshot) {
  const prefix = String(text ?? '').trimStart().toLowerCase()
  if (!prefix.startsWith('/')) return []
  const servers = new Set((snapshot?.tools || []).map(t => t.server).filter(key => key?.startsWith('custom:')))
  return [...servers].map(choice => ({ choice, command: 'mcp ' + choice.slice(7) }))
    .filter(item => ('/' + item.command).startsWith(prefix))
}

export function toolsFor(choice, snapshot) {
  if (choice === 'team' && snapshot?.execution?.strategy === 'adaptive'
      && (snapshot.execution.inference === 'cloud' || (snapshot.execution.inference === 'local'
          && !snapshot.execution.local_tools))) return []
  if (typeof choice === 'string' && choice.startsWith('custom:')) {
    const names = (snapshot?.tools || []).filter(t => t.server === choice).map(t => t.name)
    // Never let replay of a deleted service fall back to Auto.
    return names.length ? names : ['ext_unavailable']
  }
  return Object.hasOwn(AGENT_TOOLS, choice) ? AGENT_TOOLS[choice] : null
}

// The suggestion shows the full command before insertion. It never sends a request or grants tools.
export function skillCommandHints(text, choice, snapshot) {
  const prefix = /^\$([a-z0-9-]*)$/i.exec(String(text ?? '').trimStart())
  if (!prefix) return []
  const tools = toolsFor(choice)
  return (snapshot?.skills || []).flatMap(skill => {
    if (!skill.enabled || !skill.available || !skill.name.startsWith(prefix[1].toLowerCase())) return []
    if (tools && skill.tools.length && !tools.some(name => skill.tools.includes(name))) return []
    if (skill.team && tools && choice !== 'team') return []
    const server = snapshot.tools.find(t => t.server && skill.tools.includes(t.name))?.server
    const preset = skill.team ? 'team' : server
    const command = !tools && preset ? '/' + preset + ' ' : ''
    return [{ ...skill, command: command + '$' + skill.name }]
  })
}

export function choiceIssue(choice, snapshot) {
  if (!snapshot || choice === 'auto') return ''
  const names = toolsFor(choice, snapshot)
  if (!names) return 'unavailable'
  // Search is optional for opening an approved direct URL.
  const required = ['browser', 'default_browser'].includes(choice) ? names.slice(0, 1) : names
  for (const name of required) {
    const entry = snapshot.tools.find(t => t.name === name)
    if (!entry?.available) return entry?.reason || 'unavailable'
    if (choice === 'team' && !snapshot.team_tools?.includes(name)) return 'model'
  }
  return ''
}

const capabilityLabels = {
  available: ['可用', 'Available'], approval_required: ['需确认', 'Approval required'],
  each: ['每次确认', 'Review each time'], session: ['会话首次确认', 'First use per session'],
  target: ['按目标授权', 'Per target'], offline: ['完全离线不可用', 'Disabled offline'],
  mode: ['需云端＋本地', 'Hybrid only'], model: ['当前模型不支持', 'Unsupported model'],
  runtime_missing: ['未检测到运行环境', 'Runtime missing'], not_configured: ['服务未配置', 'Service not configured'],
  client: ['当前接口不支持', 'Unsupported client'], dependency: ['依赖不可用', 'Dependency unavailable'],
  unavailable: ['不可用', 'Unavailable'], not_granted: ['未授权', 'Not granted'],
  disabled: ['已停用', 'Disabled'],
}

export function capabilityLabel(key, lang) {
  return (capabilityLabels[key] || capabilityLabels.unavailable)[lang === 'en-US' ? 1 : 0]
}

const requirementLabels = {
  missing: ['需安装或修复', 'Install or repair'], missing_disabled: ['需安装并启用', 'Install and enable'],
  disabled: ['已停用', 'Disabled'], manual: ['请指定工具', 'Explicit selection required'],
  available: ['需补充目标', 'Target required'], installing: ['正在安装', 'Installing'],
  configure: ['待授权', 'Select permissions'],
}
export function requirementLabel(state, lang) {
  const pair = Object.hasOwn(requirementLabels, state) ? requirementLabels[state] : capabilityLabels.unavailable
  return pair[lang === 'en-US' ? 1 : 0]
}

export function choiceAvailable(choice, localAgent = false, snapshot = null) {
  if (snapshot) return !choiceIssue(choice, snapshot)
  if (typeof choice === 'string' && choice.startsWith('custom:')) return false
  if (toolsFor(choice)?.some(name => name.startsWith('mcp_'))) return false
  // Compatibility fallback while loading or when connected to an older backend.
  if (localAgent === 'offline' || localAgent === 'local') {
    if (['auto', 'team', 'python', 'chart', 'documents', 'files', 'desktop'].includes(choice)) return true
    return localAgent === 'local' && ['search', 'web_extract', 'default_browser', 'browser', 'host'].includes(choice)
  }
  if (localAgent === 'hybrid' || localAgent === 'cloud') return true
  return !localAgent || !CLOUD_ONLY_CHOICES.includes(choice)
}

export function executionPolicy(config) {
  if (config?.coordination?.offline) return 'offline'
  return config?.coordination?.mode || isLocalAgent(config)
}

// Whether the settings (GET /api/settings) give the Agent a model on the local Ollama server.
export function isLocalAgent(config) {
  const route = config?.modules?.agent
  return config?.connections?.find(connection => connection.id === route?.connection)?.provider === 'ollama'
}

export function toolTitle(tool, lang = 'zh-CN') {
  const titles = TOOL_TITLES[tool]
  return titles ? titles[lang === 'en-US' ? 1 : 0] : tool
}

export function newAgentReply() {
  return {
    id: crypto.randomUUID(), createdAt: Date.now(), role: 'assistant', content: '', reasoning: '',
    images: [], videos: [], charts: [], steps: [], citations: [], approvals: [], usage: null, agentError: null,
    status: 'running', turnId: null, conversationId: null,
  }
}

// Large step outputs (search results) stay in the backend's database; the browser keeps a preview.
function compact(value) {
  if (value === null || value === undefined) return null
  const text = typeof value === 'string' ? value : JSON.stringify(value)
  if (text.length <= MAX_SAVED_OUTPUT) return value
  return { truncated: true, preview: text.slice(0, MAX_SAVED_OUTPUT) }
}

export function applyAgentEvent(reply, event) {
  const step = id => reply.steps.find(item => item.id === id)
  switch (event.type) {
    case 'message.start':
      reply.turnId = event.message_id
      reply.conversationId = event.conversation_id ?? null
      if (event.skills?.length) reply.skills = event.skills
      break
    case 'text.delta':
      reply.content += event.text
      break
    case 'reasoning.delta':
      reply.reasoning += event.text
      break
    case 'step.start':
      reply.steps.push({ id: event.step_id, tool: event.tool, label: event.label, status: 'running', summary: '',
        input: keepDetails(event.tool) ? event.input : compact(event.input), output: null, progress: null, detail: '', citations: [], artifacts: [] })
      break
    case 'step.progress': {
      const item = step(event.step_id)
      if (item) Object.assign(item, { progress: event.progress, detail: event.detail })
      break
    }
    case 'approval.required':
      // A target must be selected explicitly. The decision sends only its index and the chosen scope.
      reply.approvals.push({ id: event.approval_id, stepId: event.step_id, tool: event.tool,
        summary: event.arguments_summary, cost: event.cost_estimate ?? null, choices: event.choices ?? null,
        targets: event.targets ?? null, targetIndex: null, state: 'pending', error: '' })
      break
    case 'citation':
      reply.citations.push({ id: event.id, sourceType: event.source_type, title: event.title, url: event.url ?? null,
        fileId: event.file_id ?? null, page: event.page ?? null, quote: event.quote ?? null })
      break
    case 'artifact':
      if (event.kind === 'image') reply.images.push({ url: event.uri, title: event.title, artifactId: event.artifact_id })
      else if (event.kind === 'video') reply.videos.push({ url: event.uri, title: event.title, artifactId: event.artifact_id })
      // A chart's URI holds its data; null when it cannot be drawn, so the card can say so.
      else if (event.kind === 'chart') (reply.charts ||= []).push({ title: event.title, artifactId: event.artifact_id, spec: decodeChart(event.uri) })
      break
    case 'step.end': {
      const item = step(event.step_id)
      if (!item) break
      if (item.tool === 'route_tools' && Array.isArray(event.output?.skills)) reply.skills = event.output.skills
      Object.assign(item, { status: event.status, summary: event.summary, citations: event.citations, artifacts: event.artifacts,
        input: event.input == null ? item.input : keepDetails(item.tool) ? event.input : compact(event.input),
        output: keepDetails(item.tool) ? event.output : compact(event.output) })
      if (event.status === 'completed') item.progress = 1
      for (const approval of reply.approvals) {
        if (approval.stepId === event.step_id && ['pending', 'sending'].includes(approval.state)) approval.state = 'expired'
      }
      break
    }
    case 'usage':
      reply.usage = { inputTokens: event.input_tokens, outputTokens: event.output_tokens, requests: event.requests,
        cost: event.cost ?? null, currency: event.currency ?? null }
      break
    case 'error':
      reply.agentError = { code: event.code, message: event.message, retryable: !!event.retryable }
      break
    case 'message.end':
      reply.status = event.status
      for (const approval of reply.approvals) if (['pending', 'sending'].includes(approval.state)) approval.state = 'expired'
      break
  }
  return reply
}

// A video can finish after its turn stopped (the page reloaded, the turn was stopped, the backend
// restarted). The backend keeps following it and stores it with the turn; the page asks
// GET /api/v1/agent/{turnId}/tasks about each video step that does not show a result yet.
export function videoStepsToCheck(messages) {
  return messages.flatMap(message => message.role === 'assistant' && message.turnId
    ? (message.steps || []).filter(step => step.tool === 'generate_video' && step.status !== 'completed' && !step.settled)
      .map(step => ({ message, step }))
    : [])
}

// Folds the backend's report on a step's task into the reply; true once nothing more will change.
export function applyStepTask(reply, step, task, lang = 'zh-CN') {
  if (!task) {  // No task was started: the step was declined, or stopped before the video was requested.
    Object.assign(step, { settled: true, status: step.status === 'running' ? 'cancelled' : step.status })
    return true
  }
  if (!task.done) {
    Object.assign(step, { status: 'running', progress: null, detail: lang === 'en-US' ? 'Still rendering in the background' : '仍在后台生成' })
    return false
  }
  Object.assign(step, { settled: true, status: task.step_status || step.status, summary: task.summary ?? step.summary, detail: '',
    artifacts: task.artifacts.map(item => item.id) })
  if (step.status === 'completed') step.progress = 1
  for (const artifact of task.artifacts) {
    if (artifact.kind === 'video' && !reply.videos?.some(video => video.url === artifact.uri)) {
      (reply.videos ||= []).push({ url: artifact.uri, title: artifact.title, artifactId: artifact.id })
    }
  }
  return true
}

export function formatCost(amount, currency, lang = 'zh-CN') {
  if (amount === null || amount === undefined) return ''
  const value = amount < 0.01 && amount > 0 ? '<0.01' : amount.toFixed(2)
  if (currency && currency !== 'CNY') return `${value} ${currency}`
  return lang === 'en-US' ? `¥${value}` : `${value} 元`
}
