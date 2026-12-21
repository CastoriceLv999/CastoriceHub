import test from 'node:test'
import assert from 'node:assert/strict'
import { effectScope } from 'vue'
import { useConversation } from './useConversation.js'

function sse(events) {
  return events.map(event => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join('')
}

async function waitFor(condition) {
  for (let i = 0; i < 200 && !condition(); i++) await new Promise(resolve => setTimeout(resolve, 5))
  assert.ok(condition(), 'condition not reached')
}

function setup(options = {}) {
  const scope = effectScope()
  const data = new Map()
  const requests = []
  const storage = { getItem: key => data.get(key), setItem: (key, value) => data.set(key, value) }
  const conversation = scope.run(() => useConversation({ storageKey: 'test', storage, settings: () => ({ stream: false, language: 'zh-CN', tool: 'auto' }),
    fetchImpl: async (url, init) => { requests.push(JSON.parse(init.body)); return new Response('{"content":"test answer"}') }, ...options }))
  return { scope, data, storage, requests, conversation }
}

test('selected connection and model are sent with each chat request', async () => {
  let route = { connection: 'ollama', model: 'qwen3.5:4b' }
  const { scope, requests, conversation: c } = setup({ settings: () => ({ stream: false, language: 'zh-CN', ...route }) })
  try {
    await c.send('local question')
    assert.equal(requests[0].connection, 'ollama')
    assert.equal(requests[0].model, 'qwen3.5:4b')
    route = { connection: 'bailian', model: 'cloud-model' }
    await c.send('cloud question')
    assert.equal(requests[1].connection, 'bailian')
    assert.equal(requests[1].model, 'cloud-model')
  } finally { scope.stop() }
})

test('chat send, editing, regeneration and restore use the correct context and persist', async () => {
  const { scope, conversation: c, data, requests } = setup()
  try {
    c.attachments.value = [{ file_id: 'ref', filename: 'ref.png', type: 'image' }]
    await c.send('first')
    await c.send('second')
    assert.equal(c.messages.value.length, 4)
    await c.editMessage({ index: 0, text: 'edited' })
    assert.equal(c.messages.value.length, 2)
    assert.deepEqual(requests.at(-1).messages.filter(m => m.role !== 'system').map(m => m.content), ['edited'])
    assert.deepEqual(requests.at(-1).files, ['ref'])
    c.restorePrevious()
    assert.equal(c.messages.value.length, 4)
    assert.equal(c.messages.value[0].content, 'first')
    await c.regenerate(1)
    assert.equal(c.messages.value.length, 2)
    assert.equal(c.backup.value.length, 4)
    const saved = JSON.parse(data.get('test'))
    assert.equal(saved.messages.length, 2)
    assert.equal(saved.streaming, null)
    c.clear()
    assert.equal(JSON.parse(data.get('test')).messages.length, 0)
  } finally { scope.stop() }
})

test('failed send retains draft and attachments, retry does not send the failure text', async () => {
  let fail = true
  let request
  const { scope, conversation: c } = setup({ fetchImpl: async (url, init) => {
    request = JSON.parse(init.body)
    return fail ? new Response('{"detail":"quota exhausted"}', { status: 502 }) : new Response('{"content":"recovered"}')
  } })
  try {
    c.attachments.value = [{ file_id: 'doc', filename: 'doc.txt', type: 'text' }]
    await c.send('question')
    assert.equal(c.draft.value, 'question')
    assert.equal(c.attachments.value.length, 1)
    assert.equal(c.messages.value.at(-1).isError, true)
    fail = false
    await c.regenerate(1)
    assert.deepEqual(request.messages.filter(m => m.role !== 'system').map(m => m.content), ['question'])
    assert.equal(c.messages.value.at(-1).content, 'recovered')
  } finally { scope.stop() }
})

test('agent turns use protocol v1, keep the selected tool and carry the conversation id', async () => {
  const requests = []
  const { scope, conversation: c } = setup({ agent: true, fetchImpl: async (url, init) => {
    requests.push({ url, body: JSON.parse(init.body) })
    return new Response(sse([
      { type: 'message.start', message_id: 'msg_1', protocol: 1, conversation_id: 'conv_1' },
      { type: 'step.start', step_id: 's1', tool: 'search_images', label: '正在搜索图片' },
      { type: 'artifact', artifact_id: 'a1', kind: 'image', uri: 'https://example.com/a.png', title: 'A' },
      { type: 'step.end', step_id: 's1', status: 'completed', summary: '找到 1 张图片', citations: [], artifacts: ['a1'] },
      { type: 'text.delta', text: 'Found one.' },
      { type: 'usage', input_tokens: 10, output_tokens: 3, cost: 0.03, currency: 'CNY', requests: 1 },
      { type: 'message.end', message_id: 'msg_1', status: 'completed' }]), { headers: { 'Content-Type': 'text/event-stream' } })
  } })
  try {
    c.loadSession([{ role: 'user', content: 'find', agentTool: 'search_image' }, { role: 'assistant', content: 'old' }])
    await c.regenerate(1)
    assert.equal(requests[0].url, '/api/v1/agent')
    assert.deepEqual(requests[0].body.tools, ['search_images'])
    assert.equal(requests[0].body.lang, 'zh-CN')
    assert.equal('conversation_id' in requests[0].body, false)
    const reply = c.messages.value.at(-1)
    assert.equal(reply.content, 'Found one.')
    assert.equal(reply.images.length, 1)
    assert.equal(reply.steps[0].summary, '找到 1 张图片')
    assert.equal(reply.usage.cost, 0.03)
    assert.equal(c.conversationId.value, 'conv_1')
    await c.send('again')
    assert.equal(requests[1].body.conversation_id, 'conv_1')
    assert.equal(requests[1].body.tools, null)
    c.clear()
    assert.equal(c.conversationId.value, null)
  } finally { scope.stop() }
})

test('agent distinguishes fresh attachments from documents carried across turns', async () => {
  const requests = []
  const { scope, conversation: c } = setup({ agent: true, fetchImpl: async (_, init) => {
    requests.push(JSON.parse(init.body))
    return new Response(sse([{ type: 'message.start', message_id: 'msg_1', protocol: 1 },
      { type: 'text.delta', text: 'ok' }, { type: 'message.end', message_id: 'msg_1', status: 'completed' }]),
      { headers: { 'Content-Type': 'text/event-stream' } })
  } })
  try {
    c.attachments.value = [{ file_id: 'old', filename: 'a.txt', type: 'text' }]
    await c.send('read')
    assert.equal(c.messages.value.at(-1).content, 'ok')
    await c.send('帮我写一段接雨水的C++代码并运行')
    c.attachments.value = [{ file_id: 'new', filename: 'b.txt', type: 'text' }]
    await c.send('read both')
    assert.deepEqual(requests.map(r => r.current_files), [['old'], [], ['new']])
    assert.deepEqual(requests[1].files, ['old'])
    assert.deepEqual(requests[2].files, ['new', 'old'])
  } finally { scope.stop() }
})

test('inline MCP setup refreshes capabilities and resumes without submitting another turn', async () => {
  const posts = []
  let updates = 0
  const { scope, conversation: c } = setup({ agent: true, onMcpInstalled: () => { updates++ },
    fetchImpl: async (url, init) => {
      posts.push(url)
      return new Response(sse([
        { type: 'message.start', message_id: 'one_turn', protocol: 1 },
        { type: 'step.start', step_id: 'setup', tool: 'mcp_install', label: 'Install' },
        { type: 'step.progress', step_id: 'setup', detail: 'installing' },
        { type: 'step.end', step_id: 'setup', status: 'completed', summary: 'installed' },
        { type: 'step.start', step_id: 'action', tool: 'mcp_displays', label: 'Read display' },
        { type: 'step.end', step_id: 'action', status: 'completed', summary: 'display' },
        { type: 'text.delta', text: 'result' },
        { type: 'message.end', message_id: 'one_turn', status: 'completed' },
      ]), { headers: { 'Content-Type': 'text/event-stream' } })
    } })
  try {
    await c.send('check my display')
    assert.equal(updates, 1)
    assert.deepEqual(posts, ['/api/v1/agent'])
    assert.equal(c.messages.value.length, 2)
    assert.equal(c.messages.value[1].content, 'result')
  } finally { scope.stop() }
})

test('agent approvals, steering and stopping use the turn endpoints', async () => {
  const calls = []
  let finish
  const { scope, conversation: c } = setup({ agent: true, fetchImpl: async (url, init) => {
    calls.push({ url, body: init.body ? JSON.parse(init.body) : null })
    if (url !== '/api/v1/agent') return url.endsWith('/steer') ? Response.json({ queued: true }) : Response.json({ ok: true })
    const encoder = new TextEncoder()
    return new Response(new ReadableStream({ start(controller) {
      const send = (...events) => controller.enqueue(encoder.encode(sse(events)))
      send({ type: 'message.start', message_id: 'msg_1', protocol: 1, conversation_id: 'conv_1' },
        { type: 'step.start', step_id: 'call_1', tool: 'generate_image', label: '正在生成图片' },
        { type: 'approval.required', approval_id: 'apr_1', step_id: 'call_1', tool: 'generate_image', arguments_summary: '{}', cost_estimate: { amount: 0.25, currency: 'CNY' } })
      finish = () => {
        send({ type: 'step.end', step_id: 'call_1', status: 'cancelled', summary: '已停止', citations: [], artifacts: [] },
          { type: 'usage', input_tokens: 1, output_tokens: 1, requests: 1 }, { type: 'message.end', message_id: 'msg_1', status: 'cancelled' })
        controller.close()
      }
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  } })
  try {
    const pending = c.send('draw a butterfly')
    await waitFor(() => c.streamingMsg.value?.approvals.length)
    await c.decide('apr_1', true)
    assert.equal(c.streamingMsg.value.approvals[0].state, 'approved')
    assert.deepEqual(calls.at(-1), { url: '/api/v1/agent/msg_1/approvals/apr_1', body: { approved: true } })
    await c.send('make it blue')
    assert.deepEqual(calls.at(-1), { url: '/api/v1/agent/msg_1/steer', body: { text: 'make it blue' } })
    assert.equal(c.messages.value.at(-1).content, 'make it blue')
    // A running turn keeps its tools: a command is not steered in, and stays in the composer.
    const sent = calls.length
    await c.send('/image a moth')
    assert.equal(calls.length, sent)
    assert.equal(c.draft.value, '/image a moth')
    assert.match(c.notice.value, /命令/)
    c.draft.value = ''
    await c.stop()
    assert.equal(calls.at(-1).url, '/api/v1/agent/msg_1/cancel')
    assert.equal(c.isBusy.value, true)
    finish()
    await pending
    assert.equal(c.isBusy.value, false)
    const reply = c.messages.value.at(-1)
    assert.equal(reply.isStopped, true)
    assert.equal(reply.steps[0].status, 'cancelled')
  } finally { scope.stop() }
})

test('desktop approval sends the scope and chosen index, including zero, and reports a failed save', async () => {
  const calls = []
  const targets = ['Lab\nC:\\Lab.exe', 'Lab\nD:\\Lab.exe']
  let finish
  const { scope, conversation: c } = setup({ agent: true, fetchImpl: async (url, init) => {
    if (url !== '/api/v1/agent') {
      calls.push({ url, body: JSON.parse(init.body) })
      return Response.json({ ok: true, decision: 'once' })
    }
    return new Response(new ReadableStream({ start(controller) {
      const send = (...events) => controller.enqueue(new TextEncoder().encode(sse(events)))
      send({ type: 'message.start', message_id: 'msg_1', protocol: 1, conversation_id: 'conv_1' },
        { type: 'step.start', step_id: 'call_1', tool: 'launch_app', label: '正在启动应用' },
        { type: 'approval.required', approval_id: 'apr_1', step_id: 'call_1', tool: 'launch_app', arguments_summary: '选择目标', choices: ['always', 'once'], targets })
      finish = () => {
        send({ type: 'step.end', step_id: 'call_1', status: 'completed', summary: '已提交请求', citations: [], artifacts: [] },
          { type: 'message.end', message_id: 'msg_1', status: 'completed' })
        controller.close()
      }
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  } })
  try {
    const pending = c.send('打开 Lab')
    await waitFor(() => c.streamingMsg.value?.approvals.length)
    assert.deepEqual(c.streamingMsg.value.approvals[0].targets, targets)
    assert.equal(c.streamingMsg.value.approvals[0].targetIndex, null)
    assert.equal(await c.decide('apr_1', true, 'always', 0), 'once')
    assert.deepEqual(calls, [{ url: '/api/v1/agent/msg_1/approvals/apr_1', body: { approved: true, scope: 'always', target_index: 0 } }])
    assert.match(c.notice.value, /未能保存长期授权/)
    finish()
    await pending
  } finally { scope.stop() }
})

test('folder approvals send the chosen scope and say when "always" could not be saved', async () => {
  const calls = []
  let finish
  // The backend's decision for each approval: it could not save the second folder in the settings.
  const decisions = { apr_1: 'always', apr_2: 'session', apr_3: 'declined' }
  const { scope, conversation: c } = setup({ agent: true, fetchImpl: async (url, init) => {
    calls.push({ url, body: init.body ? JSON.parse(init.body) : null })
    if (url !== '/api/v1/agent') return Response.json({ ok: true, decision: decisions[url.split('/').at(-1)] })
    const encoder = new TextEncoder()
    return new Response(new ReadableStream({ start(controller) {
      const send = (...events) => controller.enqueue(encoder.encode(sse(events)))
      const ask = (index, tool) => [{ type: 'step.start', step_id: `call_${index}`, tool, label: '…' },
        { type: 'approval.required', approval_id: `apr_${index}`, step_id: `call_${index}`, tool, arguments_summary: `D:\\${index}`, choices: ['always', 'session'] }]
      send({ type: 'message.start', message_id: 'msg_1', protocol: 1, conversation_id: 'conv_1' },
        ...ask(1, 'list_folder'), ...ask(2, 'read_file'), ...ask(3, 'read_file'))
      finish = () => {
        send({ type: 'text.delta', text: 'Done.' }, { type: 'message.end', message_id: 'msg_1', status: 'completed' })
        controller.close()
      }
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
  } })
  try {
    const pending = c.send('summarize my reports')
    await waitFor(() => c.streamingMsg.value?.approvals.length === 3)
    assert.deepEqual(c.streamingMsg.value.approvals.map(item => item.choices), Array(3).fill(['always', 'session']))
    assert.equal(await c.decide('apr_1', true, 'always'), 'always')
    assert.deepEqual(calls.at(-1), { url: '/api/v1/agent/msg_1/approvals/apr_1', body: { approved: true, scope: 'always' } })
    assert.equal(c.notice.value, '')
    assert.equal(await c.decide('apr_2', true, 'always'), 'session')
    assert.equal(c.notice.value, '未能把文件夹加入设置中的列表；在本次会话中仍可读取。')
    assert.equal(await c.decide('apr_3', false, 'session'), 'declined')
    assert.deepEqual(calls.at(-1), { url: '/api/v1/agent/msg_1/approvals/apr_3', body: { approved: false } })
    assert.deepEqual(c.streamingMsg.value.approvals.map(item => item.state), ['approved', 'approved', 'declined'])
    finish()
    await pending
  } finally { scope.stop() }
})

test('storage failure is visible and does not prevent a successful response', async () => {
  const { scope, conversation: c } = setup({ storage: { getItem: () => null, setItem() { throw Error('quota') } } })
  try {
    await c.send('question')
    assert.ok(c.saveError.value.includes('自动保存失败'))
    assert.equal(c.messages.value.at(-1).content, 'test answer')
  } finally { scope.stop() }
})

test('restoring an interrupted conversation does not send a model request', () => {
  let calls = 0
  const saved = JSON.stringify({ version: 1, messages: [{ role: 'user', content: 'q' }], streaming: { role: 'assistant', content: 'partial' } })
  const { scope, conversation: c } = setup({ storage: { getItem: () => saved, setItem() {} }, fetchImpl: () => { calls++ } })
  try {
    assert.equal(c.messages.value.at(-1).isInterrupted, true)
    assert.equal(c.isBusy.value, false)
    assert.equal(calls, 0)
  } finally { scope.stop() }
})

test('a video that outlives its turn is fetched from the backend and announced', async () => {
  const video = { id: 'call_video', tool: 'generate_video', label: '正在生成视频', status: 'running', summary: '', progress: 0.4, detail: '正在生成' }
  const declined = { id: 'call_other', tool: 'generate_video', label: '正在生成视频', status: 'declined', summary: '已拒绝执行此步骤' }
  const saved = JSON.stringify({ version: 1, messages: [{ role: 'user', content: 'make a video' },
    { role: 'assistant', content: 'No video.', turnId: 'msg_0', steps: [declined], videos: [] }],
  streaming: { role: 'assistant', content: '', turnId: 'msg_1', steps: [video], videos: [] } })
  const reports = [[{ id: 'task-1', kind: 'video', status: 'RUNNING', step_id: 'call_video', done: false, step_status: 'cancelled', summary: '', artifacts: [] }],
    [{ id: 'task-1', kind: 'video', status: 'SUCCEEDED', step_id: 'call_video', done: true, step_status: 'completed', summary: '已生成 5 秒视频',
      artifacts: [{ id: 'a1', kind: 'video', uri: '/uploads/video_1.mp4', title: 'Butterflies' }] }]]
  const urls = []
  const { scope, conversation: c } = setup({ agent: true, taskCheckMs: 5, storage: { getItem: () => saved, setItem() {} },
    fetchImpl: async url => { urls.push(url); return Response.json({ tasks: url.includes('msg_1') ? reports.shift() ?? [] : [] }) } })
  try {
    const reply = c.messages.value.at(-1)
    await waitFor(() => reply.steps[0].detail === '仍在后台生成')
    assert.equal(reply.steps[0].status, 'running')
    assert.equal(c.messages.value[1].steps[0].settled, true)  // Declined: asked once, then left alone.
    await waitFor(() => reply.videos.length === 1)
    assert.deepEqual(reply.videos[0], { url: '/uploads/video_1.mp4', title: 'Butterflies', artifactId: 'a1' })
    assert.equal(reply.steps[0].status, 'completed')
    assert.equal(reply.steps[0].summary, '已生成 5 秒视频')
    assert.equal(c.notice.value, '视频已生成。')
    await new Promise(resolve => setTimeout(resolve, 30))
    assert.deepEqual(urls, ['/api/v1/agent/msg_0/tasks', '/api/v1/agent/msg_1/tasks', '/api/v1/agent/msg_1/tasks'])
  } finally { scope.stop() }
})

test('stopping a pending request exits busy state and persists a stopped reply', async () => {
  const { scope, conversation: c, data } = setup({ fetchImpl: (url, init) => new Promise((resolve, reject) => {
    init.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
  }) })
  try {
    const pending = c.send('question')
    assert.equal(c.isBusy.value, true)
    c.stop()
    await pending
    assert.equal(c.isBusy.value, false)
    assert.equal(c.messages.value.at(-1).isStopped, true)
    assert.equal(JSON.parse(data.get('test')).streaming, null)
  } finally { scope.stop() }
})

test('slash commands choose the tool for one agent message', async () => {
  const requests = []
  let local = false
  const { scope, conversation: c } = setup({ agent: true, settings: () => ({ language: 'en-US', tool: 'documents', localAgent: local }),
    fetchImpl: async (url, init) => {
      requests.push(JSON.parse(init.body))
      return new Response(sse([{ type: 'message.start', message_id: `msg_${requests.length}`, protocol: 1 }, { type: 'text.delta', text: 'ok' },
        { type: 'message.end', message_id: `msg_${requests.length}`, status: 'completed' }]), { headers: { 'Content-Type': 'text/event-stream' } })
    } })
  try {
    await c.send('/search  weather in Hangzhou')
    assert.deepEqual(requests[0].tools, ['web_search'])
    assert.equal(requests[0].messages.at(-1).content, 'weather in Hangzhou')
    assert.equal(c.messages.value[0].agentTool, 'search')
    assert.equal(c.messages.value[0].command, 'search')
    // A path is not a command, and the page's tool applies again.
    await c.send('/home/notes.txt summary')
    assert.deepEqual(requests[1].tools, ['search_documents'])
    assert.equal(requests[1].messages.at(-1).content, '/home/notes.txt summary')
    assert.equal(c.messages.value[2].command, undefined)
    // A command without a request, or one the local Agent model cannot use, is not sent and stays in the composer.
    await c.send('/image')
    assert.equal(requests.length, 2)
    assert.equal(c.draft.value, '/image')
    assert.match(c.notice.value, /after \/image/)
    c.draft.value = ''
    local = true
    await c.send('/code 2 ** 10')
    assert.equal(requests.length, 2)
    assert.equal(c.draft.value, '/code 2 ** 10')
    assert.match(c.notice.value, /DashScope/)
    c.draft.value = ''
    await c.send('/video butterflies over flowers')
    assert.deepEqual(requests[2].tools, ['generate_video'])
    assert.equal(c.notice.value, '')
    // Editing can change the command; without one the page's tool applies again.
    await c.editMessage({ index: 0, text: '/image a butterfly' })
    assert.deepEqual(requests[3].tools, ['generate_image'])
    assert.deepEqual([c.messages.value[0].content, c.messages.value[0].command], ['a butterfly', 'image'])
    await c.editMessage({ index: 0, text: 'a moth' })
    assert.deepEqual(requests[4].tools, ['search_documents'])
    assert.deepEqual([c.messages.value[0].content, c.messages.value[0].command], ['a moth', undefined])
    await c.editMessage({ index: 0, text: '/code print(1)' })
    assert.equal(requests.length, 5)
    assert.match(c.notice.value, /DashScope/)
    await c.send('/team task A\ntask B')
    assert.equal(requests[5].team, true)
    assert.deepEqual(requests[5].tools, ['run_python', 'list_folder', 'read_file'])
    assert.equal(requests[5].messages.at(-1).content, 'task A\ntask B')
    await c.send('Follow up')
    assert.equal(requests[6].team, undefined)
    assert.deepEqual(requests[6].tools, ['search_documents'])
  } finally { scope.stop() }
})

test('custom MCP commands are single-turn and reject missing aliases before sending', async () => {
  const requests = []
  const capabilities = { tools: [{ name: 'ext_math__add', server: 'custom:math', available: true }] }
  const { scope, conversation: c } = setup({ agent: true,
    settings: () => ({ tool: 'auto', language: 'zh-CN', localAgent: 'local', capabilities }),
    fetchImpl: async (url, init) => {
      requests.push(JSON.parse(init.body))
      return new Response(sse([{ type: 'message.start', message_id: 'msg_s', protocol: 1 },
        { type: 'text.delta', text: 'ok' }, { type: 'message.end', message_id: 'msg_s', status: 'completed' }]))
    } })
  try {
    await c.send('/mcp math 1 + 2')
    assert.deepEqual(requests[0].tools, ['ext_math__add'])
    assert.equal(requests[0].messages.at(-1).content, '1 + 2')
    assert.equal(c.messages.value[0].command, 'mcp math')
    await c.send('hello')
    assert.equal(requests[1].tools, null)
    await c.send('/mcp deleted 1 + 2')
    assert.equal(requests.length, 2)
  } finally { scope.stop() }
})

test('the chat page sends slash commands as text', async () => {
  const { scope, requests, conversation: c } = setup()
  try {
    await c.send('/search weather')
    assert.equal(requests[0].messages.at(-1).content, '/search weather')
    assert.equal(c.messages.value[0].command, undefined)
  } finally { scope.stop() }
})
