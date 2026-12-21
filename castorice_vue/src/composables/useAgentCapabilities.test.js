import test from 'node:test'
import assert from 'node:assert/strict'
import { capabilities, refreshCapabilities } from './useAgentCapabilities.js'
import { choiceAvailable, choiceIssue, capabilityLabel } from '../utils/agentEvents.js'

function data(model, available) {
  return { capability_version: 1, model, tools: [
    { name: 'run_python', available, reason: available ? null : 'runtime_missing' },
    { name: 'web_search', available: true },
    { name: 'web_extract', available: false, reason: 'not_configured' },
    { name: 'list_folder', available: true },
    { name: 'read_file', available: true },
    { name: 'run_host_code', available: false, reason: 'offline' },
  ], team_tools: ['run_python'], languages: [] }
}

test('capabilities override static choices and explain missing dependencies', () => {
  const snapshot = data('local', false)
  assert.equal(choiceAvailable('auto', 'local', snapshot), true)
  assert.equal(choiceAvailable('python', 'hybrid', snapshot), false)
  assert.equal(choiceAvailable('host', 'hybrid', snapshot), false)
  assert.equal(choiceIssue('desktop', snapshot), 'unavailable')
  assert.equal(choiceIssue('web_extract', snapshot), 'not_configured')
  snapshot.tools.push({ name: 'open_url', available: true })
  assert.equal(choiceAvailable('default_browser', 'hybrid', snapshot), true)
  assert.equal(choiceAvailable('search', 'local', snapshot), true)
  assert.equal(choiceIssue('team', data('local', true)), 'model')
  assert.equal(capabilityLabel(choiceIssue('python', snapshot), 'zh-CN'), '未检测到运行环境')
  assert.equal(capabilityLabel('offline', 'en-US'), 'Disabled offline')
})

test('MCP tools require the full registered profile and reflect saved switches', () => {
  const profile = { tools: ['mcp_read', 'mcp_click', 'mcp_refresh', 'mcp_browser'].map(name => ({ name, available: true })) }
  assert.equal(choiceAvailable('playwright', 'local', profile), true)
  assert.equal(choiceAvailable('windows', 'local', profile), false)
  assert.equal(choiceAvailable('playwright', 'local'), false)
  for (const [id, methods] of Object.entries({
    filesystem: ['mcp_file_info', 'mcp_file_tail'], office: ['mcp_office'], git: ['mcp_git_log', 'mcp_git_branches'],
  })) {
    const data = { tools: methods.map(name => ({ name, available: true })) }
    assert.equal(choiceAvailable(id, 'local'), false)
    assert.equal(choiceAvailable(id, 'local', data), true)
    data.tools.pop()
    assert.equal(choiceAvailable(id, 'local', data), false)
  }
  profile.tools[0] = { name: 'mcp_read', available: false, reason: 'disabled' }
  assert.equal(choiceIssue('playwright', profile), 'disabled')
  assert.equal(capabilityLabel('disabled', 'zh-CN'), '已停用')
})

test('a stale response cannot replace capabilities after switching mode', async () => {
  let resolve
  const old = refreshCapabilities('zh-CN', () => new Promise(r => { resolve = r }))
  assert.equal(capabilities.loading, true)
  await refreshCapabilities('en-US', async (url, opts) => {
    assert.equal(opts.cache, 'no-store')
    assert.equal(url, '/api/v1/agent/capabilities?lang=en-US')
    return Response.json(data('new', false))
  })
  resolve(Response.json(data('old', true)))
  await old
  assert.equal(capabilities.data.model, 'new')
  assert.equal(capabilities.loading, false)
  assert.equal(capabilities.error, false)
})

test('an unavailable endpoint clears stale results and keeps older clients usable', async () => {
  await refreshCapabilities('zh-CN', async () => Response.json({ tools: [] }))
  assert.equal(capabilities.data, null)
  assert.equal(capabilities.error, true)
  assert.equal(choiceAvailable('host', 'offline', capabilities.data), false)
  await refreshCapabilities('zh-CN', async () => Response.json(data('restored', true)))
  assert.equal(capabilities.data.model, 'restored')
  assert.equal(capabilities.error, false)
})
