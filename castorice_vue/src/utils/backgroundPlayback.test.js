import test from 'node:test'
import assert from 'node:assert/strict'
import { backgroundMediaStyle, backgroundSource, shouldPlayBackground } from './backgroundPlayback.js'

test('default background uses the original local video only if bundled', () => {
  const settings = { background_mode: 'default', background_asset: '/settings-assets/old.mp4' }
  assert.deepEqual(backgroundSource(settings, true), { mode: 'video', url: '/media/Castorice.mp4' })
  assert.deepEqual(backgroundSource(settings, false), { mode: 'none', url: '' })
})

test('custom image and video work independently of bundled assets and style changes', () => {
  for (const mode of ['video', 'image']) {
    const settings = { background_mode: mode, background_asset: '/settings-assets/mine' }
    const original = backgroundSource(settings, false)
    assert.deepEqual(original, { mode, url: settings.background_asset })
    assert.deepEqual(backgroundSource({ ...settings, background_blur: 4, background_dim: 0.2, background_fit: 'contain' }, true), original)
    assert.equal(backgroundSource({ ...settings, background_asset: '' }, true).mode, 'none')
  }
  for (const mode of ['gradient', 'color', 'unknown']) {
    assert.equal(backgroundSource({ background_mode: mode }, true).mode, 'none')
  }
  assert.equal(backgroundMediaStyle({ background_blur: 0 }).filter, 'none')
  assert.deepEqual(backgroundMediaStyle({ background_blur: 4, background_fit: 'contain' }), {
    objectFit: 'contain', filter: 'blur(4px)', '--overscan': '8px',
  })
})

test('a user gesture overrides reduced motion only, respecting background and pause settings', () => {
  const settings = { hidden: false, pauseHidden: true, reduced: false, manual: false, paused: false }
  assert.equal(shouldPlayBackground(settings), true)
  assert.equal(shouldPlayBackground({ ...settings, reduced: true }), false)
  assert.equal(shouldPlayBackground({ ...settings, reduced: true, manual: true }), true)
  assert.equal(shouldPlayBackground({ ...settings, hidden: true, manual: true }), false)
  assert.equal(shouldPlayBackground({ ...settings, hidden: true, pauseHidden: false }), true)
  assert.equal(shouldPlayBackground({ ...settings, paused: true, manual: true }), false)
})
