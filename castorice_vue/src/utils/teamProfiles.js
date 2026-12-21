import { teamAvatar } from './agentEvents.js'

// Only the same-origin, versioned image path can be rendered in the desktop UI.
export function portrait(card) {
  if (!card?.avatar || !/^[a-z0-9-]+$/.test(card.id) || !/^[a-f0-9]{64}$/.test(card.avatar.sha256)) return ''
  return '/api/v1/agent/team/avatars/' + card.id + '.gif?v=' + card.avatar.sha256
}

export function actor(team, id, original) {
  const card = team?.cards?.find(item => id ? item.id === id : item.name === original)
  if (card) return { name:card.display_name, avatar:portrait(card) }
  return { name:original || 'Agent', avatar:team?.cards ? '' : teamAvatar(original) }
}
