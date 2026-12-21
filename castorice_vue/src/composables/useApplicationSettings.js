import { reactive } from 'vue'

export const application = reactive({ config: null, error: '', models: {}, loaded: false, pendingRoutes: {} })
export const defaultAppearance = { user_name: '你', assistant_name: 'Castorice', user_avatar: '', assistant_avatar: '', avatar_shape: 'circle', background_mode: 'default', background_asset: '', background_color: '#100b25', background_fit: 'cover', background_dim: 0, background_blur: 0, pause_hidden: true, reduce_motion: false, font_size: 16, music_enabled: true, music_volume: .45, send_key: 'enter', system_prompt: '' }
export async function settingsRequest(path = '', options = {}) {
  const response = await fetch('/api/settings' + path, options)
  let result
  try { result = await response.json() } catch { throw new Error('后台设置服务不可用，请检查后台是否已更新并启动') }
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '设置请求失败')
  return result
}
let pendingLoad
export async function loadApplicationSettings() {
  if (pendingLoad) return pendingLoad
  pendingLoad = (async () => {
    try { application.config = await settingsRequest(); application.error = ''; application.loaded = true }
    catch (error) { application.error = error.message }
  })().finally(() => { pendingLoad = null })
  return pendingLoad
}
export async function saveApplicationSettings(config) {
  const result = await settingsRequest('', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(config) })
  application.config = result
  application.error = ''
  return result
}
export async function refreshModels(connection) {
  const result = await settingsRequest('/models', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ connection }) })
  // Ollama says what each model can do. Older versions leave it out of the list; ask for each model then.
  if (application.config?.connections.find(c => c.id === connection)?.provider === 'ollama') {
    await Promise.all(result.models.filter(model => !Array.isArray(model.capabilities)).map(async model => {
      try {
        const answer = await settingsRequest('/capabilities', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ connection, model: model.id }) })
        if (Array.isArray(answer.capabilities)) model.capabilities = answer.capabilities
      } catch { /* unknown capabilities: the model stays selectable */ }
    }))
  }
  application.models[connection] = result.models
  return result
}
// Modules that only DashScope's own tools or generation services can serve. The Agent may also use a
// model on the local Ollama server. The backend checks the same rule when saving (configuration.py).
const DASHSCOPE_ONLY = ['web_search', 'image', 'video']
export function connectionAllowed(module, connection) {
  if (connection?.provider === 'modelbest') return ['chat', 'vision', 'document'].includes(module)
  if (module === 'agent') return connection?.provider === 'ollama'
  return !DASHSCOPE_ONLY.includes(module) || connection?.provider === 'dashscope'
}
// What a module needs from a model. Ollama lists each model's capabilities; cloud lists do not, so
// every model on them counts as suitable.
const MODEL_NEEDS = { chat: ['completion'], document: ['completion'], vision: ['completion', 'vision'], agent: ['completion', 'tools'], embedding: ['embedding'] }
export function suitableModels(module, models = []) {
  const needs = MODEL_NEEDS[module] || []
  return models.filter(model => !Array.isArray(model.capabilities) || needs.every(need => model.capabilities.includes(need)))
}
// The model to use once a connection's models are known: the current one if it suits the module, else the
// module's default (when the connection has it), else the first suitable model; '' when none suits.
export function pickModel(module, models, current, preferred) {
  const ids = suitableModels(module, models).map(model => model.id)
  return [current, preferred].find(id => id && ids.includes(id)) || ids[0] || ''
}
export function routeFor(module) { return application.config?.modules[module] }
export function appearance() { return application.config?.appearance || defaultAppearance }
