// IDs also appear in desktop deep links and setup requests. Keep them stable.
export const settingsGroups = [
  { label: '中枢', items: [
    { id: 'models', label: '模型与 API', icon: 'bot' },
    { id: 'connections', label: '连接与密钥', icon: 'key' },
    { id: 'team', label: 'Agent 团队', icon: 'team' },
    { id: 'clients', label: '应用接入', icon: 'apps' },
  ] },
  { label: '扩展与权限', items: [
    { id: 'skills', label: '技能库', icon: 'tool' },
    { id: 'mcp', label: 'MCP 工具', icon: 'plug' },
    { id: 'md', label: 'Studio 接入', icon: 'link' },
    { id: 'data', label: '数据与隐私', icon: 'shield' },
  ] },
  { label: '偏好', items: [
    { id: 'identity', label: '角色与头像', icon: 'user' },
    { id: 'appearance', label: '背景与外观', icon: 'palette' },
    { id: 'parameters', label: '功能参数', icon: 'settings' },
    { id: 'about', label: '关于与诊断', icon: 'info' },
  ] },
]

const entries = settingsGroups.flatMap(group => group.items)
export function settingsEntry(id) {
  return entries.find(entry => entry.id === id) || entries.find(entry => entry.id === 'connections')
}

// Offsets are relative to the viewport centre. Keep the entire panel reachable.
export function clampSettingsOffset(x, y, viewportWidth, viewportHeight, width, height) {
  const dx = Math.max(0, (viewportWidth - width) / 2 - 6)
  const dy = Math.max(0, (viewportHeight - height) / 2 - 6)
  return { x: Math.min(dx, Math.max(-dx, x)), y: Math.min(dy, Math.max(-dy, y)) }
}
