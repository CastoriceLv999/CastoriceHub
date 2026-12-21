import test from 'node:test'
import assert from 'node:assert/strict'
import { toRaw } from 'vue'
import { application, connectionAllowed, pickModel, refreshModels, suitableModels } from './useApplicationSettings.js'

test('which connections each module can use', () => {
  const providers = [{ provider: 'dashscope' }, { provider: 'ollama' }, { provider: 'compatible' }]
  const allowed = module => providers.map(connection => connectionAllowed(module, connection))
  assert.deepEqual(allowed('agent'), [false, true, false])
  assert.deepEqual(allowed('chat'), [true, true, true])
  assert.deepEqual(allowed('embedding'), [true, true, true])
  for (const module of ['web_search', 'image', 'video']) assert.deepEqual(allowed(module), [true, false, false], module)
  assert.equal(connectionAllowed('agent', undefined), false)
})

test('a new connection gets a model that suits the module', () => {
  // As Ollama 0.40 lists them: the embedding model also claims tools, but cannot complete text.
  const local = [{ id: 'qwen3-embedding:0.6b', capabilities: ['tools', 'thinking', 'embedding'] },
    { id: 'qwen3.5:4b', capabilities: ['completion', 'vision', 'tools', 'thinking'] }]
  assert.deepEqual(suitableModels('agent', local).map(model => model.id), ['qwen3.5:4b'])
  assert.deepEqual(suitableModels('vision', local).map(model => model.id), ['qwen3.5:4b'])
  assert.deepEqual(suitableModels('embedding', local).map(model => model.id), ['qwen3-embedding:0.6b'])
  assert.equal(pickModel('agent', local, 'qwen4-35b-a3b', 'qwen4-35b-a3b'), 'qwen3.5:4b')
  assert.equal(pickModel('agent', local, 'qwen3.5:4b', 'qwen4-35b-a3b'), 'qwen3.5:4b')
  assert.equal(pickModel('agent', local.slice(0, 1), 'qwen4-35b-a3b', 'qwen4-35b-a3b'), '')
  // Cloud lists say nothing about capabilities: keep a listed model, else take the module's default.
  const cloud = [{ id: 'qwen-plus' }, { id: 'qwen4-35b-a3b' }]
  assert.equal(pickModel('agent', cloud, 'qwen3.5:4b', 'qwen4-35b-a3b'), 'qwen4-35b-a3b')
  assert.equal(pickModel('agent', cloud, 'qwen-plus', 'qwen4-35b-a3b'), 'qwen-plus')
  assert.equal(pickModel('chat', [{ id: 'deepseek-chat' }], 'qwen3.5:4b', 'qwen4-35b-a3b'), 'deepseek-chat')
})

test('an Ollama list without capabilities asks for each model', async () => {
  const originalFetch = globalThis.fetch, requests = []
  application.config = { connections: [{ id: 'ollama', provider: 'ollama' }] }
  globalThis.fetch = async (url, options) => {
    requests.push([url, JSON.parse(options.body).model ?? null])
    const body = url.endsWith('/models') ? { models: [{ id: 'qwen3.5:4b' }, { id: 'embed:1b', capabilities: ['embedding'] }] } : { capabilities: ['completion', 'tools'] }
    return { ok: true, json: async () => body }
  }
  try {
    const result = await refreshModels('ollama')
    assert.deepEqual(result.models, [{ id: 'qwen3.5:4b', capabilities: ['completion', 'tools'] }, { id: 'embed:1b', capabilities: ['embedding'] }])
    assert.deepEqual(requests, [['/api/settings/models', null], ['/api/settings/capabilities', 'qwen3.5:4b']])
    assert.equal(toRaw(application.models.ollama), result.models)
  } finally {
    globalThis.fetch = originalFetch
    application.config = null
    application.models = {}
  }
})
