import test from 'node:test'
import assert from 'node:assert/strict'
import { AGENT_TOOLS, CLOUD_ONLY_CHOICES, SLASH_COMMANDS, applyAgentEvent, applyStepTask, choiceAvailable, formatCost, isLocalAgent, newAgentReply, parseSlashCommand, slashCommandHints, teamAvatar, toolsFor, toolTitle, videoStepsToCheck } from './agentEvents.js'
import { CHART_URI_PREFIX } from './chart.js'

const apply = (reply, ...events) => { for (const event of events) applyAgentEvent(reply, event); return reply }

test('adaptive cloud teams submit text only and never inherit the local tool preset', () => {
  const data = {execution:{strategy:'adaptive', inference:'cloud'}, tools:[], team_tools:[]}
  assert.deepEqual(toolsFor('team', data), [])
  assert.equal(choiceAvailable('team', 'hybrid', data), true)
  data.execution = {strategy:'adaptive', inference:'local', local_tools:true}
  assert.deepEqual(toolsFor('team', data), ['run_python','list_folder','read_file'])
})

test('a missing tool is advice only and keeps its setup status in history', async () => {
  const { requirementLabel } = await import('./agentEvents.js')
  const data = { mode: 'needs_tool', tools: [], skills: [], ranking: 'hybrid',
    requirements: [{ server: 'windows', title: 'Windows-MCP', state: 'missing', tools: ['mcp_displays'] }] }
  const reply = newAgentReply()
  apply(reply, { type: 'step.start', tool: 'route_tools', step_id: 'r1' },
    { type: 'step.end', step_id: 'r1', status: 'completed', output: data, summary: 'setup' })
  assert.deepEqual(reply.steps[0].output, data)
  assert.equal(reply.approvals.length, 0)
  assert.equal(requirementLabel('missing', 'zh-CN'), '需安装或修复')
  assert.equal(requirementLabel('disabled', 'en-US'), 'Disabled')
  assert.equal(requirementLabel('manual', 'zh-CN'), '请指定工具')
})

test('custom commands expose only the selected server and fail closed on missing capabilities', async () => {
  const { customCommands } = await import('./agentEvents.js')
  const data = { tools: [
    { name: 'ext_math__add', server: 'custom:math', available: true },
    { name: 'ext_other__add', server: 'custom:other', available: false, reason: 'disabled' },
  ] }
  assert.deepEqual(customCommands('/mcp ma', data), [{ choice: 'custom:math', command: 'mcp math' }])
  assert.deepEqual(parseSlashCommand('/mcp math add 3 and 5'), { choice: 'custom:math', command: 'mcp math', text: 'add 3 and 5' })
  assert.equal(parseSlashCommand('/mcp math').text, '')
  assert.deepEqual(toolsFor('custom:math', data), ['ext_math__add'])
  assert.deepEqual(toolsFor('custom:math'), ['ext_unavailable'])
  assert.equal(choiceAvailable('custom:missing', 'local', data), false)
  assert.equal(choiceAvailable('custom:math', 'local', data), true)
  assert.equal(choiceAvailable('custom:other', 'local', data), false)
})

test('skills preserve explicit tool choice, show MCP commands and remain separate from tool calls', async () => {
  const { skillCommandHints } = await import('./agentEvents.js')
  const snapshot = { tools: [{ name: 'mcp_read', server: 'playwright' }], skills: [
    { name: 'browser-interaction', enabled: true, available: true, tools: ['mcp_read'] },
    { name: 'team-review', enabled: true, available: true, team: true, tools: [] },
    { name: 'programming', enabled: false, available: true, tools: ['run_host_code'] },
    { name: 'missing', enabled: true, available: false, tools: ['other'] },
  ] }
  assert.deepEqual(skillCommandHints('$', 'auto', snapshot).map(s => s.command),
    ['/playwright $browser-interaction', '/team $team-review'])
  assert.equal(skillCommandHints('$bro', 'playwright', snapshot)[0].command, '$browser-interaction')
  assert.equal(skillCommandHints('$', 'python', snapshot).length, 0)
  assert.equal(skillCommandHints('regular text $', 'auto', snapshot).length, 0)
  const reply = newAgentReply()
  const skills = [{ name: 'web-research', title: '联网检索', reason: 'task' }]
  applyAgentEvent(reply, { type: 'message.start', message_id: 'a', skills })
  assert.deepEqual(reply.skills, skills)
  assert.equal(reply.steps.length, 0)
})

test('local routing reports selected skills without inventing tool calls', () => {
  const reply = newAgentReply()
  applyAgentEvent(reply, { type: 'step.start', step_id: 'route_1', tool: 'route_tools', label: 'Selecting' })
  const skills = [{ name: 'data-chart', title: '图表绘制', reason: 'semantic' }]
  applyAgentEvent(reply, { type: 'step.end', step_id: 'route_1', status: 'completed', summary: 'Selected',
    output: { tools: ['create_chart'], skills, mode: 'tools' } })
  assert.deepEqual(reply.skills, skills)
  assert.equal(reply.steps.length, 1)
  assert.equal(toolTitle('route_tools', 'zh-CN'), '智能选择')
  assert.equal(reply.approvals.length, 0)
})

test('policy changes keep the on-device tools and gate network and host commands', () => {
  for (const key of ['search', 'browser', 'default_browser', 'web_extract', 'host']) {
    assert.equal(choiceAvailable(key, 'local'), true)
    assert.equal(choiceAvailable(key, 'offline'), false)
  }
  for (const key of ['code', 'image_gen', 'video_gen']) {
    assert.equal(choiceAvailable(key, 'offline'), false)
    assert.equal(choiceAvailable(key, 'local'), false)
    assert.equal(choiceAvailable(key, 'hybrid'), true)
  }
  for (const key of ['auto', 'team', 'python', 'documents', 'desktop']) assert.equal(choiceAvailable(key, 'local'), true)
  assert.equal(toolTitle('cloud_review', 'zh-CN'), '云端复核')
})

test('team steps keep each member, full task and report across interleaved updates', () => {
  assert.equal(teamAvatar('Denia·Dark'), '/avatars/team/Denia%C2%B7Dark.gif')
  assert.equal(teamAvatar('Castorice'), '/avatars/team/Castorice.gif')
  assert.equal(teamAvatar('../other'), '')
  const input = { agent: 'Denia·Dark', parent: 'Castorice', task: 'A'.repeat(1200) }
  const output = 'B'.repeat(4000)
  const reply = apply(newAgentReply(),
    { type: 'step.start', step_id: 'a', tool: 'subtask', input },
    { type: 'step.start', step_id: 'b', tool: 'subtask', input: { agent: 'Robin', task: 'sum' } },
    { type: 'step.progress', step_id: 'b', detail: 'Computing' },
    { type: 'step.end', step_id: 'a', status: 'completed', output })
  assert.deepEqual(reply.steps[0].input, input)
  assert.equal(reply.steps[0].output, output)
  assert.equal(reply.steps[1].detail, 'Computing')
  assert.equal(reply.steps[1].status, 'running')
})

test('steps, progress, citations, artifacts and usage fold into the reply', () => {
  const reply = apply(newAgentReply(),
    { type: 'message.start', message_id: 'msg_1', protocol: 1, conversation_id: 'conv_1' },
    { type: 'reasoning.delta', text: 'Thinking.' },
    { type: 'step.start', step_id: 'call_1', tool: 'generate_video', label: '正在生成视频', input: { prompt: 'sea' } },
    { type: 'step.progress', step_id: 'call_1', progress: 0.4, detail: '正在生成，已用时 60 秒' },
    { type: 'citation', id: 'c1', source_type: 'document', title: 'report.pdf', file_id: 'doc1', page: 3, quote: 'Revenue grew.' },
    { type: 'artifact', artifact_id: 'a1', kind: 'video', uri: '/uploads/video_1.mp4', title: 'sea' },
    { type: 'artifact', artifact_id: 'a2', kind: 'image', uri: '/uploads/image_1.png', title: 'frame' },
    { type: 'step.end', step_id: 'call_1', status: 'completed', summary: '已生成 5 秒视频', citations: ['c1'], artifacts: ['a1', 'a2'], output: { video: '/uploads/video_1.mp4' } },
    { type: 'text.delta', text: 'Here it is.' },
    { type: 'usage', input_tokens: 100, output_tokens: 20, cost: 3.61, currency: 'CNY', requests: 2 },
    { type: 'message.end', message_id: 'msg_1', status: 'completed' })
  assert.equal(reply.turnId, 'msg_1')
  assert.equal(reply.conversationId, 'conv_1')
  assert.equal(reply.reasoning, 'Thinking.')
  assert.equal(reply.content, 'Here it is.')
  assert.deepEqual(reply.steps[0], { id: 'call_1', tool: 'generate_video', label: '正在生成视频', status: 'completed', summary: '已生成 5 秒视频',
    input: { prompt: 'sea' }, output: { video: '/uploads/video_1.mp4' }, progress: 1, detail: '正在生成，已用时 60 秒', citations: ['c1'], artifacts: ['a1', 'a2'] })
  assert.deepEqual(reply.citations[0], { id: 'c1', sourceType: 'document', title: 'report.pdf', url: null, fileId: 'doc1', page: 3, quote: 'Revenue grew.' })
  assert.deepEqual(reply.videos.map(video => video.url), ['/uploads/video_1.mp4'])
  assert.deepEqual(reply.images.map(image => image.url), ['/uploads/image_1.png'])
  assert.deepEqual(reply.usage, { inputTokens: 100, outputTokens: 20, requests: 2, cost: 3.61, currency: 'CNY' })
  assert.equal(reply.status, 'completed')
})

test('unanswered approvals expire with their step and errors are kept', () => {
  const reply = apply(newAgentReply(),
    { type: 'step.start', step_id: 'call_1', tool: 'generate_image', label: '正在生成图片' },
    { type: 'approval.required', approval_id: 'apr_1', step_id: 'call_1', tool: 'generate_image', arguments_summary: '{"n":1}', cost_estimate: { amount: 0.25, currency: 'CNY' } })
  assert.equal(reply.approvals[0].state, 'pending')
  assert.deepEqual(reply.approvals[0].cost, { amount: 0.25, currency: 'CNY' })
  assert.equal(reply.approvals[0].choices, null)  // A plain "approve" button.
  apply(reply, { type: 'step.start', step_id: 'call_2', tool: 'read_file', label: '正在读取文件' },
    { type: 'approval.required', approval_id: 'apr_2', step_id: 'call_2', tool: 'read_file', arguments_summary: '读取未授权位置的文件（只读）：\nD:\\a.txt', choices: ['always', 'session'] })
  assert.deepEqual(reply.approvals[1].choices, ['always', 'session'])
  assert.equal(reply.approvals[1].summary, '读取未授权位置的文件（只读）：\nD:\\a.txt')
  apply(reply, { type: 'step.end', step_id: 'call_1', status: 'declined', summary: '已拒绝执行此步骤', citations: [], artifacts: [] },
    { type: 'error', code: 'budget_exceeded', message: '本轮费用已达到上限（10.00 CNY）。', retryable: false },
    { type: 'message.end', message_id: 'msg_1', status: 'incomplete' })
  assert.equal(reply.approvals[0].state, 'expired')
  assert.equal(reply.approvals[1].state, 'expired')  // The turn ended before an answer.
  assert.equal(reply.steps[0].status, 'declined')
  assert.equal(reply.agentError.code, 'budget_exceeded')
  assert.equal(reply.status, 'incomplete')
})

test('large step output keeps only a preview', () => {
  const reply = apply(newAgentReply(), { type: 'step.start', step_id: 's1', tool: 'web_search', label: '正在联网搜索' },
    { type: 'step.end', step_id: 's1', status: 'completed', summary: 'done', citations: [], artifacts: [], output: 'x'.repeat(10000) })
  assert.equal(reply.steps[0].output.truncated, true)
  assert.equal(reply.steps[0].output.preview.length, 4000)
})

test('a chart artifact becomes a chart card, or a notice when it cannot be drawn', () => {
  const spec = { version: 1, chart_type: 'line', title: '访问量', categories: ['1月', '2月'], series: [{ name: '访问量', values: [3, 5] }], unit: '', caption: '' }
  const uri = CHART_URI_PREFIX + Buffer.from(JSON.stringify(spec)).toString('base64')
  const reply = apply(newAgentReply(), { type: 'step.start', step_id: 's1', tool: 'create_chart', label: '正在绘制图表' },
    { type: 'artifact', artifact_id: 'a1', kind: 'chart', uri, title: '访问量' },
    { type: 'artifact', artifact_id: 'a2', kind: 'chart', uri: `${CHART_URI_PREFIX}e30=`, title: 'broken' },
    { type: 'step.end', step_id: 's1', status: 'completed', summary: '已绘制图表：访问量', citations: [], artifacts: ['a1', 'a2'] })
  assert.deepEqual(reply.charts.map(item => [item.artifactId, item.title, item.spec?.type ?? null]), [['a1', '访问量', 'line'], ['a2', 'broken', null]])
  assert.deepEqual(reply.charts[0].spec.series, [{ name: '访问量', values: [3, 5] }])
  assert.deepEqual(reply.images, [])
})

test('local code choices stay separate and review never loses a long source tail', async () => {
  const { codeReview } = await import('./agentEvents.js')
  for (const [choice, tool] of [['host', 'run_host_code'], ['python', 'run_python']]) {
    assert.deepEqual(toolsFor(choice), [tool])
    assert.equal(choiceAvailable(choice, true), true)
    assert.equal(parseSlashCommand('/' + choice + ' 2 + 3').choice, choice)
  }
  const source = '# comment\n'.repeat(800) + '\nprint(42)'
  const summary = 'review\nfolder\n\n' + source
  const reply = newAgentReply()
  applyAgentEvent(reply, { type: 'step.start', step_id: 'h', tool: 'run_host_code', input: { code: source } })
  applyAgentEvent(reply, { type: 'approval.required', approval_id: 'a', tool: 'run_host_code', step_id: 'h',
    arguments_summary: summary, choices: ['once'] })
  assert.deepEqual(codeReview(reply.approvals[0].summary), { warning: 'review\nfolder', source })
  assert.equal(reply.steps[0].input.code, source)
  assert.deepEqual(reply.approvals[0].choices, ['once'])
})

test('tool menu, titles and costs', () => {
  assert.equal(toolsFor('auto'), null)
  assert.deepEqual(toolsFor('search'), ['web_search'])
  assert.deepEqual(toolsFor('desktop'), ['search_apps', 'launch_app', 'open_folder', 'close_app'])
  assert.equal(toolTitle('close_app', 'zh-CN'), '退出应用')
  assert.equal(choiceAvailable('desktop', true), true)
  assert.equal(choiceAvailable('browser', true), true)
  assert.deepEqual(toolsFor('browser'), ['open_in_app_browser', 'web_search', 'web_extract'])
  assert.equal(toolTitle('open_in_app_browser', 'zh-CN'), '在 VS Code 内置浏览器中打开')
  assert.equal(choiceAvailable('default_browser', true), true)
  assert.deepEqual(toolsFor('default_browser'), ['open_url', 'web_search', 'web_extract'])
  assert.equal(toolTitle('open_url', 'zh-CN'), '用默认浏览器打开')
  assert.equal(toolTitle('launch_app', 'zh-CN'), '启动应用')
  assert.equal(toolTitle('open_folder', 'en-US'), 'Open folder')
  assert.equal(toolTitle('search_apps', 'zh-CN'), '查找应用')
  assert.deepEqual(toolsFor('video_gen'), ['generate_video'])
  assert.deepEqual(toolsFor('chart'), ['create_chart'])
  assert.equal(toolTitle('create_chart', 'en-US'), 'Chart')
  assert.equal(toolsFor('unknown'), null)
  assert.equal(toolTitle('search_documents'), '文档检索')
  assert.equal(toolTitle('generate_image', 'en-US'), 'Image generation')
  assert.equal(formatCost(3.6, 'CNY'), '3.60 元')
  assert.equal(formatCost(0.004, 'CNY', 'en-US'), '¥<0.01')
  assert.equal(formatCost(null, null), '')
})

test('a local Agent model cannot use the tools that run on DashScope', () => {
  const config = { connections: [{ id: 'bailian', provider: 'dashscope' }, { id: 'ollama', provider: 'ollama' }],
    modules: { agent: { connection: 'ollama', model: 'qwen3.5:4b' } } }
  assert.equal(isLocalAgent(config), true)
  assert.equal(isLocalAgent({ ...config, modules: { agent: { connection: 'bailian', model: 'qwen4-35b-a3b' } } }), false)
  assert.equal(isLocalAgent(null), false)
  for (const choice of ['auto', 'search', 'web_extract', 'chart', 'documents', 'image_gen', 'video_gen']) assert.equal(choiceAvailable(choice, true), true, choice)
  for (const choice of CLOUD_ONLY_CHOICES) {
    assert.ok(Object.hasOwn(AGENT_TOOLS, choice), choice)
    assert.equal(choiceAvailable(choice, true), false, choice)
    assert.equal(choiceAvailable(choice, false), true, choice)
  }
})

test('the file tools work with a local or a DashScope Agent model, with or without granted folders', () => {
  assert.deepEqual(toolsFor('files'), ['list_folder', 'read_file'])
  assert.equal(toolTitle('read_file'), '文件读取')
  assert.equal(toolTitle('list_folder', 'en-US'), 'Folder listing')
  assert.equal(choiceAvailable('files', true), true)
  assert.equal(choiceAvailable('files'), true)
})

test('video steps without a result are checked until the backend reports one', () => {
  const step = (id, status, extra = {}) => ({ id, tool: 'generate_video', status, summary: '', ...extra })
  const reply = { role: 'assistant', turnId: 'msg_1', videos: [], steps: [step('v1', 'cancelled'), step('v2', 'completed'), step('v3', 'failed', { settled: true }),
    { id: 's1', tool: 'web_search', status: 'cancelled' }] }
  const messages = [{ role: 'user', content: 'q' }, reply, { role: 'assistant', steps: [step('v4', 'running')] }]
  assert.deepEqual(videoStepsToCheck(messages).map(item => item.step.id), ['v1'])

  const [{ step: video }] = videoStepsToCheck(messages)
  assert.equal(applyStepTask(reply, video, { done: false }, 'en-US'), false)
  assert.equal(video.status, 'running')
  assert.equal(video.detail, 'Still rendering in the background')
  const done = { done: true, step_status: 'completed', summary: 'Generated a 5-second video', artifacts: [{ id: 'a2', kind: 'video', uri: '/uploads/v.mp4', title: '' }] }
  assert.equal(applyStepTask(reply, video, done), true)
  assert.equal(applyStepTask(reply, video, done), true)
  assert.deepEqual(reply.videos, [{ url: '/uploads/v.mp4', title: '', artifactId: 'a2' }])
  assert.deepEqual([video.status, video.summary, video.progress, video.detail, video.artifacts, video.settled],
    ['completed', 'Generated a 5-second video', 1, '', ['a2'], true])
  assert.deepEqual(videoStepsToCheck(messages), [])

  const never = step('v5', 'running')
  assert.equal(applyStepTask(reply, never, undefined), true)
  assert.deepEqual([never.status, never.settled], ['cancelled', true])
})

test('slash commands are read from the start of a message', () => {
  assert.deepEqual(parseSlashCommand('/search weather in Hangzhou'), { command: 'search', choice: 'search', text: 'weather in Hangzhou' })
  assert.deepEqual(parseSlashCommand(' /Image\na purple butterfly '), { command: 'image', choice: 'image_gen', text: 'a purple butterfly' })
  assert.deepEqual(parseSlashCommand('/video'), { command: 'video', choice: 'video_gen', text: '' })
  assert.equal(parseSlashCommand('/code 2 ** 10').choice, 'code')
  for (const text of ['/home/notes.txt', '/searching for', 'please /search this', '/chart 1 2 3', '', undefined]) assert.equal(parseSlashCommand(text), null, text)
  for (const choice of Object.values(SLASH_COMMANDS)) assert.ok(toolsFor(choice), choice)
  assert.deepEqual(slashCommandHints('/'), ['search', 'image', 'video', 'code', 'python', 'host', 'team', 'playwright', 'windows', 'filesystem', 'office', 'git'])
  assert.deepEqual(toolsFor('filesystem'), ['mcp_file_info', 'mcp_file_tail'])
  assert.deepEqual(toolsFor('office'), ['mcp_office'])
  assert.deepEqual(toolsFor('git'), ['mcp_git_log', 'mcp_git_branches'])
  assert.deepEqual(toolsFor('playwright'), ['mcp_read', 'mcp_refresh', 'mcp_click', 'mcp_browser'])
  assert.deepEqual(toolsFor('windows'), ['mcp_displays', 'mcp_desktop', 'mcp_switch'])
  assert.deepEqual(slashCommandHints('/S'), ['search'])
  assert.deepEqual(slashCommandHints('/search '), [])
  assert.deepEqual(slashCommandHints('search'), [])
})
