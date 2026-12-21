import test from 'node:test'
import assert from 'node:assert/strict'
import { actor, portrait } from './teamProfiles.js'

const digest = 'a'.repeat(64)
const dark = {id:'denia-dark', name:'Denia·Dark', display_name:'Dark', avatar:{sha256:digest,path:'https://example.com'}}
const team = {cards:[dark, {id:'denia', name:'Denia', display_name:'Denia', avatar:null}]}

test('new and historical worker records use the same profile without mixing the two Denias', () => {
  assert.equal(actor(team, 'denia-dark', 'Denia').name,'Dark')
  assert.equal(actor(team, undefined, 'Denia·Dark').name,'Dark')
  assert.equal(actor(team, 'denia', 'Denia').avatar,'')
  assert.equal(actor(team, 'unknown', 'Unknown').avatar,'')
  assert.equal(actor(null, null, 'Robin').avatar,'/avatars/team/Robin.gif')
})

test('only same-origin asset paths with a pinned version are rendered', () => {
  assert.equal(portrait(dark), '/api/v1/agent/team/avatars/denia-dark.gif?v=' + digest)
  assert.equal(portrait({...dark,id:'../file'}),'')
  assert.equal(portrait({...dark,avatar:{sha256:'?'}}),'')
})
