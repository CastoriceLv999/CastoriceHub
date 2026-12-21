import { reactive } from 'vue'

// One snapshot for the main selector, settings and slash commands. A late response
// for a previous connection or language must never overwrite the current policy.
export const capabilities = reactive({ data: null, loading: false, error: false })
let generation = 0

export async function refreshCapabilities(lang = 'zh-CN', fetchImpl = fetch, force = false) {
  const request = ++generation
  capabilities.loading = true
  capabilities.error = false
  capabilities.data = null
  try {
    const res = await fetchImpl('/api/v1/agent/capabilities?lang=' + encodeURIComponent(lang) + (force ? '&refresh=true' : ''), { cache: 'no-store' })
    if (!res.ok) throw new Error('capabilities')
    const data = await res.json()
    if (data.capability_version !== 1 || !Array.isArray(data.tools) || !Array.isArray(data.languages)) throw new Error('schema')
    if (request === generation) capabilities.data = data
  } catch {
    if (request === generation) capabilities.error = true
  } finally {
    if (request === generation) capabilities.loading = false
  }
}
