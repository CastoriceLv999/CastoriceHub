import { test } from 'node:test'
import assert from 'node:assert/strict'
import { clampSettingsOffset, settingsEntry, settingsGroups } from './settingsSurface.js'

test('settings groups retain deep links and expose each legacy destination once', () => {
  const ids = settingsGroups.flatMap(group => group.items.map(item => item.id))
  const old = ['connections', 'models', 'team', 'skills', 'mcp', 'clients', 'md', 'identity', 'appearance', 'parameters', 'data', 'about']
  assert.deepEqual(ids.sort(), old.sort())
  for (const id of old) {
    const tab = settingsEntry(id)
    assert.equal(tab.id, id)
    assert.ok(tab.icon && tab.label)
  }
  assert.equal(settingsEntry(undefined).id, 'connections')
  assert.equal(settingsEntry('unknown').id, 'connections')
})

test('dragging has no dead zone and keeps a margin around every edge', () => {
  assert.deepEqual(clampSettingsOffset(2, -3, 1600, 900, 1120, 804), { x: 2, y: -3 })
  assert.deepEqual(clampSettingsOffset(800, -600, 1600, 900, 1120, 804), { x: 234, y: -42 })
  assert.deepEqual(clampSettingsOffset(-900, 699, 1600, 900, 1120, 804), { x: -234, y: 42 })
})

test('resizing or switching to a narrow layout keeps the title bar reachable', () => {
  const { x, y } = clampSettingsOffset(234, -42, 360, 660, 344, 644)
  assert.deepEqual({ x, y }, { x: 2, y: -2 })
  const centered = clampSettingsOffset(234, -42, 360, 660, 360, 660)
  assert.equal(Math.abs(centered.x) + Math.abs(centered.y), 0)
})
