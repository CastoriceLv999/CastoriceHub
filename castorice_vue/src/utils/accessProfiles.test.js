import test from 'node:test'
import assert from 'node:assert/strict'
import { addPermissions, commonNames, commonPolicy, grantable, profileOptions } from './accessProfiles.js'

const row = name => ({ name, available: true, requires: [] })
const catalog = [...commonNames.map(row), row(commonPolicy), row('close_app'), row('run_host_code')]
const sets = [{ id: 'common', tools: catalog.map(t => t.name) }]

test('daily permissions never expand to arbitrary tools or the automatic policy', () => {
  const [p] = profileOptions(sets, catalog, ['web_search'])
  assert.deepEqual(p.tools.map(t => t.name), commonNames)
  assert.equal(p.added.length, 4)
  assert.deepEqual(addPermissions(['open_folder'], p.tools), ['open_folder', ...commonNames])
})
test('pairing presets respect the requested and currently assignable subset', () => {
  const limited = catalog.filter(t => ['launch_app','web_search'].includes(t.name))
  const [p] = profileOptions(sets, [limited[0], {...limited[1], available:false}], [])
  assert.deepEqual(p.tools.map(t => t.name), ['launch_app'])
  assert.equal(grantable(catalog, ['launch_app'],['run_host_code']).length, 0)
  assert.equal(profileOptions(sets, [], []).length, 0)
})
test('suggestions preserve dependencies and reject overflowing the request limit', () => {
  const items = [{...row('sample'), requires:['other']}]
  assert.equal(grantable(items, ['sample'],['sample']).length, 0)
  assert.deepEqual(addPermissions([],items), ['other','sample'])
  assert.throws(() => addPermissions(Array.from({length:32},(_,i) => 't'+i),[row('extra')]))
})
