// Generate the bearer credential in the settings page. Only its SHA-256 verifier leaves it.
function hex(bytes) {
  return Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('')
}

export async function createPairing() {
  const token = 'md_' + hex(crypto.getRandomValues(new Uint8Array(32)))
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(token))
  return { token, verifier: hex(new Uint8Array(hash)) }
}

// Preserve the registration ID on the wire, including existing pairings.
export function clientLabel(id) {
  return id === 'castorice-md' ? 'Castorice Studio' : id
}

export function mdEndpoint(port) {
  return 'http://127.0.0.1:' + (String(port) === '18573' ? '18573' : '8000') + '/api/v1'
}

export function toggleTool(catalog, selected, name, enabled) {
  const next = new Set(selected)
  const tool = catalog.find(item => item.name === name)
  if (!tool) return [...next]
  if (enabled) {
    next.add(name)
    for (const needed of tool.requires) next.add(needed)
  } else {
    next.delete(name)
    for (const other of catalog) if (other.requires.includes(name)) next.delete(other.name)
  }
  return [...next]
}

export const mdStatus = {
  running: '执行中', completed: '完成', cancelled: '已取消', incomplete: '提前结束', failed: '失败',
}
