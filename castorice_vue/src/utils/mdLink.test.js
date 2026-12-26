import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { clientLabel, createPairing, mdEndpoint, toggleTool } from './mdLink.js'

test('Studio pairing labels only replace the stable Studio client ID', () => {
  assert.equal(clientLabel('castorice-md'), 'Castorice Studio')
  assert.equal(clientLabel('castorice-md-helper'), 'castorice-md-helper')
  assert.equal(clientLabel('other-client'), 'other-client')
})

test('Studio only needs the verifier on the server and each pairing is independent', async () => {
  const { token, verifier } = await createPairing()
  assert.match(token, /^md_[a-f0-9]{64}$/)
  assert.equal(verifier, createHash('sha256').update(token).digest('hex'))
  assert.notEqual(token, (await createPairing()).token)
})

test('Studio addresses follow the stable desktop proxy and development backend', () => {
  assert.equal(mdEndpoint('18573'), 'http://127.0.0.1:18573/api/v1')
  assert.equal(mdEndpoint('5173'), 'http://127.0.0.1:8000/api/v1')
})

test('selecting and removing a prerequisite keeps the allowed set consistent', () => {
  const catalog = [{ name: 'a', requires: [] }, { name: 'b', requires: ['a'] }]
  const enabled = toggleTool(catalog, ['chart'], 'b', true)
  assert.deepEqual(enabled.sort(), ['a', 'b', 'chart'])
  assert.deepEqual(toggleTool(catalog, enabled, 'a', false), ['chart'])
  assert.deepEqual(toggleTool(catalog, [], 'missing', true), [])
})
