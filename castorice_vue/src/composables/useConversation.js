import { ref, watch, onScopeDispose } from 'vue'
import { checkedResponse, readEvents } from '../utils/stream.js'
import { readConversation, writeConversation, replayConversation, requestFiles, validMessages } from '../utils/conversation.js'
import { applyAgentEvent, applyStepTask, choiceAvailable, choiceIssue, capabilityLabel, newAgentReply, parseSlashCommand, toolsFor, videoStepsToCheck } from '../utils/agentEvents.js'

// After asking the backend to stop a turn, wait this long for its last events before dropping the connection.
const CANCEL_GRACE_MS = 5000
// How often to ask about a video that is still rendering after its turn stopped.
const TASK_CHECK_MS = 10000

export function useConversation({ storageKey, agent = false, settings, storage, fetchImpl = (...args) => fetch(...args), taskCheckMs = TASK_CHECK_MS, onMcpInstalled }) {
  let localStore = storage
  try { localStore ??= globalThis.localStorage } catch {}
  const loaded = localStore ? readConversation(localStore, storageKey) : { messages: [], attachments: [], draft: '', backup: null, error: '浏览器不允许保存会话，当前内容只能保留到页面关闭。' }
  const messages = ref(loaded.messages)
  const attachments = ref(loaded.attachments)
  const draft = ref(loaded.draft)
  const backup = ref(loaded.backup)
  const conversationId = ref(loaded.conversationId || null)
  const streamingMsg = ref(null)
  const isBusy = ref(false)
  const saveError = ref(loaded.error || '')
  const notice = ref('')
  let controller
  let timer
  let cancelTimer
  let taskTimer
  let taskCheck = null
  let checkAgain = false
  let disposed = false
  function persist() {
    clearTimeout(timer)
    timer = null
    try {
      if (!localStore) throw new Error('Storage unavailable')
      writeConversation(localStore, storageKey, { messages: messages.value, attachments: attachments.value, draft: draft.value, backup: backup.value, streaming: streamingMsg.value,
        ...(agent ? { conversationId: conversationId.value } : {}) })
      saveError.value = ''
    } catch { saveError.value = '自动保存失败，请检查浏览器存储空间；当前页面中的对话仍可继续使用。' }
  }
  function scheduleSave() { if (!timer) timer = setTimeout(persist, 250) }
  watch([messages, attachments, draft, streamingMsg, backup, conversationId], scheduleSave, { deep: true, flush: 'sync' })
  watch(isBusy, busy => { if (!busy) persist() }, { flush: 'sync' })
  if (loaded.recovered) persist()
  const page = typeof window === 'undefined' ? null : window
  page?.addEventListener('pagehide', persist)
  page?.addEventListener('beforeunload', persist)

  // A video can finish after its turn stopped. The backend stores it with the turn, and the page asks
  // until each video step shows a result, then announces it.
  async function followVideos() {
    clearTimeout(taskTimer)
    const pending = videoStepsToCheck(messages.value)
    const english = settings?.()?.language === 'en-US'
    let waiting = false
    for (const turnId of new Set(pending.map(item => item.message.turnId))) {
      let tasks
      try {
        tasks = (await (await checkedResponse(await fetchImpl(`/api/v1/agent/${encodeURIComponent(turnId)}/tasks`))).json()).tasks
      } catch { waiting = true; continue }
      for (const { message, step } of pending.filter(item => item.message.turnId === turnId)) {
        const task = tasks.find(item => item.step_id === step.id)
        if (!applyStepTask(message, step, task, english ? 'en-US' : 'zh-CN')) waiting = true
        else if (task) notice.value = step.status === 'completed' ? (english ? 'The video is ready.' : '视频已生成。') : (english ? 'The video could not be generated.' : '视频生成失败。')
      }
    }
    if (waiting && !disposed) taskTimer = setTimeout(checkVideos, taskCheckMs)
  }
  function checkVideos() {
    if (!agent || disposed) return Promise.resolve()
    if (taskCheck) { checkAgain = true; return taskCheck }
    taskCheck = followVideos().finally(() => {
      taskCheck = null
      if (checkAgain) { checkAgain = false; checkVideos() }
    })
    return taskCheck
  }

  const history = () => messages.value.filter(message => !message.isError && !message.isAgentError && !(message.isStopped && !message.content)).map(({ role, content }) => ({ role, content }))
  const post = (url, body) => fetchImpl(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, ...(body ? { body: JSON.stringify(body) } : {}) })

  // Agent turns use event protocol v1: steps, approvals, citations and artifacts arrive as typed events.
  async function agentTurn(options, user) {
    const response = await fetchImpl('/api/v1/agent', {
      method: 'POST', signal: controller.signal, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ messages: history(), files: user.agentTool?.startsWith('custom:') ? requestFiles([user]) : requestFiles(messages.value),
        tools: toolsFor(user.agentTool || options.tool, options.capabilities),
        current_files: requestFiles([user]),
        ...((user.agentTool || options.tool) === 'team' ? { team: true } : {}),
        thinking: true, lang: options.language === 'en-US' ? 'en-US' : 'zh-CN', ...(conversationId.value ? { conversation_id: conversationId.value } : {}) }),
    })
    for await (const event of readEvents(response)) {
      applyAgentEvent(streamingMsg.value, event)
      if (event.type === 'step.end' && event.status === 'completed' &&
          streamingMsg.value.steps?.some(s => s.id === event.step_id && s.tool === 'mcp_install')) {
        onMcpInstalled?.()
      }
      if (event.type === 'message.start' && event.conversation_id) conversationId.value = event.conversation_id
    }
    const reply = streamingMsg.value
    if (reply.status === 'running') throw new Error('回复意外中断，请重试')
    if (reply.status === 'cancelled') { const error = new Error('cancelled'); error.name = 'AbortError'; throw error }
    if (reply.status === 'failed') throw new Error(reply.agentError?.message || '回复失败')
  }

  // On the Agent page a slash command chooses the tool for that message. Returns
  // the fields for the message ({} without a command), or null after saying why the command cannot be used.
  function commandFields(text, options) {
    const command = agent ? parseSlashCommand(text) : null
    if (!command) return {}
    const english = options.language === 'en-US'
    if (command.command === 'mcp') {
      notice.value = english ? 'Use /mcp service-name task. Add a local service in MCP settings.' : '请输入 /mcp 服务名 任务。可在「应用设置 → MCP 工具」添加服务。'
      return null
    }
    if (!command.text) notice.value = english ? `Write what you need after /${command.command}.` : `请在 /${command.command} 后写出你的需求。`
    else if (!choiceAvailable(command.choice, options.localAgent, options.capabilities)) {
      if (options.capabilities) {
        notice.value = '/' + command.command + ' · ' + capabilityLabel(choiceIssue(command.choice, options.capabilities), options.language)
        return null
      }
      if (options.localAgent === 'offline') {
        notice.value = english ? 'This command is unavailable offline.' : '完全离线时不能使用这个命令。'
        return null
      }
      if (options.localAgent === 'local') {
        notice.value = english ? 'This command requires hybrid mode.' : '这个命令需要切换到云端＋本地模式。'
        return null
      }
      notice.value = english ? `/${command.command} needs a DashScope model for the Agent; switch the model above.` : `/${command.command} 需要 Agent 使用百炼模型，请在上方切换模型。`
    } else return { content: command.text, agentTool: command.choice, command: command.command }
    return null
  }

  // Puts back a message that was not sent. The composer clears its text after the send handler returns.
  async function keepDraft(text) {
    await null
    if (!draft.value) draft.value = text
  }

  async function generate(text, replay) {
    if (isBusy.value || !text.trim()) return
    const options = settings()
    if (replay) {
      backup.value = JSON.parse(JSON.stringify(messages.value))
      messages.value = replay.messages
    } else {
      const fields = commandFields(text, options)
      if (!fields) return keepDraft(text)
      backup.value = null
      messages.value.push({ id: crypto.randomUUID(), createdAt: Date.now(), role: 'user', content: text.trim(), files: attachments.value.map(file => ({ ...file })),
        agentTool: agent ? options.tool : undefined, ...fields })
      draft.value = ''
    }
    const consumed = attachments.value.map(file => file.file_id)
    const user = messages.value.findLast(message => message.role === 'user')
    isBusy.value = true
    notice.value = ''
    controller = new AbortController()
    streamingMsg.value = agent ? newAgentReply() : { id: crypto.randomUUID(), createdAt: Date.now(), role: 'assistant', content: '', reasoning: '', images: [], searchResults: [], toolInfo: '', toolCalls: [] }
    persist()
    try {
      if (agent) await agentTurn(options, user)
      else {
        const payload = {
          ...(options.connection ? { connection: options.connection, model: options.model } : {}),
          messages: [{ role: 'system', content: options.language === 'en-US' ? 'Answer in English.' : '请用中文回答。' }, ...history()],
          files: requestFiles(messages.value), thinking: options.thinking, image_mode: options.image_mode, enable_search: options.enable_search,
        }
        const response = await fetchImpl(options.stream ? '/api/chat/stream' : '/api/chat', {
          method: 'POST', signal: controller.signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
        })
        if (options.stream) {
          for await (const event of readEvents(response)) {
            const result = streamingMsg.value
            result.content += event.content || ''
            result.reasoning += event.reasoning || ''
          }
        } else {
          await checkedResponse(response)
          Object.assign(streamingMsg.value, await response.json())
        }
      }
      const reply = streamingMsg.value
      if (!reply.content.trim() && !reply.images.length && !reply.videos?.length && !reply.charts?.length && !reply.agentError) throw new Error('模型未返回有效内容，请重试')
      messages.value.push({ ...reply, isToolCalling: false })
      if (!replay) attachments.value = attachments.value.filter(file => !consumed.includes(file.file_id))
    } catch (error) {
      const stopped = error.name === 'AbortError'
      const partial = streamingMsg.value
      for (const item of partial.steps || []) {
        if (item.tool === 'subtask' && item.status === 'running') item.status = stopped ? 'cancelled' : 'failed'
      }
      messages.value.push({ ...partial, isToolCalling: false, isStopped: stopped, isError: !stopped, isAgentError: agent && !stopped,
        content: stopped ? partial.content || (options.language === 'en-US' ? 'Generation stopped.' : '已停止生成。') : `${partial.content ? partial.content + '\n\n' : ''}请求失败：${error.message}` })
      if (!replay && !stopped && !draft.value) draft.value = text
    } finally {
      clearTimeout(cancelTimer)
      streamingMsg.value = null
      controller = null
      isBusy.value = false
    }
    checkVideos()
  }
  // While an agent turn runs, a new message steers it: it reaches the model before its next request.
  async function steer(text) {
    const turnId = streamingMsg.value?.turnId
    let queued = false
    if (turnId) {
      try {
        const response = await checkedResponse(await post(`/api/v1/agent/${turnId}/steer`, { text }))
        queued = (await response.json()).queued === true
      } catch {}
    }
    if (queued && streamingMsg.value?.turnId === turnId) {
      messages.value.push({ id: crypto.randomUUID(), createdAt: Date.now(), role: 'user', content: text, files: [], steered: true })
      return true
    }
    if (!draft.value) draft.value = text
    notice.value = '这一轮已无法追加消息，回复结束后请重新发送。'
    return false
  }
  function send(text) {
    if (agent && isBusy.value) {
      if (!text.trim()) return
      // A running turn keeps its tools, so a command waits for the next message.
      if (parseSlashCommand(text) || /^\s*(?:\$[a-z0-9-]+|\/skills)(?:\s|$)/i.test(text)) {
        notice.value = settings?.()?.language === 'en-US' ? 'A command starts a new message: send it when this reply ends.' : '命令只能用于新消息，请在本次回复结束后发送。'
        return keepDraft(text)
      }
      return steer(text.trim())
    }
    return generate(text)
  }
  // `scope` is one of the approval's `choices`. Returns the backend's decision ('once', 'session',
  // 'always' or 'declined'), or nothing when the answer did not get through.
  async function decide(approvalId, approved, scope, targetIndex) {
    const reply = streamingMsg.value
    const approval = reply?.approvals?.find(item => item.id === approvalId)
    if (!reply?.turnId || approval?.state !== 'pending') return
    approval.state = 'sending'
    approval.error = ''
    try {
      const response = await checkedResponse(await post(`/api/v1/agent/${reply.turnId}/approvals/${approvalId}`,
        { approved, ...(approved && scope ? { scope } : {}),
          ...(approved && Number.isInteger(targetIndex) ? { target_index: targetIndex } : {}) }))
      const decision = (await response.json().catch(() => ({}))).decision ?? (approved ? scope || 'once' : 'declined')
      if (approval.state === 'sending') approval.state = approved ? 'approved' : 'declined'
      if (scope === 'always' && decision === 'once') {
        notice.value = settings?.()?.language === 'en-US'
          ? 'The permission could not be saved. Only this request was approved.'
          : '未能保存长期授权，已改为仅允许本次操作。'
      } else if (scope === 'always' && decision === 'session') {
        notice.value = settings?.()?.language === 'en-US'
          ? 'The folder could not be added to the list in Settings; it can still be read in this conversation.'
          : '未能把文件夹加入设置中的列表；在本次会话中仍可读取。'
      }
      return decision
    } catch (error) {
      if (approval.state === 'sending') { approval.state = 'pending'; approval.error = error.message }
    }
  }
  function editMessage({ index, text, files }) {
    if (isBusy.value) return
    const options = settings()
    const fields = commandFields(text, options)
    if (!fields) return
    const replay = replayConversation(messages.value, index, fields.content ?? text, files)
    const user = replay.messages.at(-1)
    // Without a command the edited message uses the tool chosen on the page again.
    if (agent && !fields.command && user.command) Object.assign(user, { agentTool: options.tool, command: undefined })
    Object.assign(user, fields)
    return generate(user.content, replay)
  }
  function regenerate(index) {
    if (isBusy.value) return
    const replay = replayConversation(messages.value, index)
    return generate(replay.messages.at(-1).content, replay)
  }
  function restorePrevious() {
    if (!isBusy.value && backup.value) { messages.value = backup.value; backup.value = null; persist() }
  }
  function loadSession(value) {
    if (isBusy.value || !validMessages(value)) return
    messages.value = JSON.parse(JSON.stringify(value))
    attachments.value = []
    draft.value = ''
    backup.value = null
    conversationId.value = null
    persist()
    checkVideos()
  }
  function clear() { loadSession([]) }
  // An agent turn is asked to stop, so the backend closes its steps; the connection is dropped if it does not end soon.
  async function stop() {
    const turnId = agent ? streamingMsg.value?.turnId : null
    const current = controller
    if (turnId && current) {
      try {
        await checkedResponse(await post(`/api/v1/agent/${turnId}/cancel`))
        cancelTimer = setTimeout(() => current.abort(), CANCEL_GRACE_MS)
        return
      } catch {}
    }
    current?.abort()
  }
  onScopeDispose(() => { disposed = true; persist(); controller?.abort(); clearTimeout(timer); clearTimeout(cancelTimer); clearTimeout(taskTimer); page?.removeEventListener('pagehide', persist); page?.removeEventListener('beforeunload', persist) })
  checkVideos()
  return { messages, attachments, draft, backup, streamingMsg, isBusy, saveError, notice, conversationId, send, steer, decide, editMessage, regenerate, restorePrevious, loadSession, clear, stop, persist }
}
