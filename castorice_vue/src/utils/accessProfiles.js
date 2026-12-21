// Profiles are additive, bounded by both the current catalog and the pending request.
export const commonPolicy = 'allow_common_defaults'
export const commonNames = ['search_apps', 'launch_app', 'web_search', 'web_extract', 'open_url']

export function grantable(catalog, requested, names) {
  const allowed = new Set(requested)
  const wanted = new Set(names)
  return catalog.filter(t => allowed.has(t.name) && wanted.has(t.name) &&
    (t.assignable ?? t.available) && (t.requires ?? []).every(x => allowed.has(x)))
}

export function profileOptions(profiles, catalog, current) {
  const offered = catalog.map(t => t.name)
  return profiles.map(p => {
    // Only trusted daily actions can ever be added by a preset.
    const tools = grantable(catalog, offered, p.tools.filter(n => commonNames.includes(n)))
    return { ...p, tools, added: tools.filter(t => !current.includes(t.name)) }
  }).filter(p => p.tools.length)
}

export function addPermissions(current, tools) {
  const next = new Set(current)
  for (const t of tools) {
    for (const dep of t.requires ?? []) next.add(dep)
    next.add(t.name)
  }
  if (next.size > 32) throw new Error('最多选择 32 项权限，请先取消不用的权限。')
  return [...next]
}
