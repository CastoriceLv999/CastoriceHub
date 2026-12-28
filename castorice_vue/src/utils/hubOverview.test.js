import {test} from 'node:test'
import assert from 'node:assert/strict'
import {greeting, agentRoute, recentRows} from './hubOverview.js'

test('recent work is bounded, chronological, and restores the originating workspace even when ids coincide',()=>{
  const chats=[{id:'a',timestamp:16},{id:'b',timestamp:15},{id:'c',timestamp:10}]
  const agents=[{id:'a',timestamp:20},{id:'b',timestamp:13}]
  assert.deepEqual(recentRows(chats, agents).map(x=>[x.id,x.page]),[['a','agent'],['a','chat'],['b','chat']])
  assert.equal(chats[0].page,undefined)
  assert.deepEqual(recentRows(),[])
})
test('Hub summary distinguishes a local route, cloud provider, adaptive scheduling and forced offline',()=>{
  const config={coordination:{mode:'hybrid',hybrid_provider:'modelbest',modelbest_model:'m1',cloud_model:'m2'},
    modules:{agent:{model:'local',connection:'pc'}},connections:[{id:'pc',provider:'ollama'}]}
  assert.deepEqual(agentRoute(config),{label:'智能调度 · 面壁',model:'m1'})
  config.coordination.hybrid_provider='dashscope'
  assert.deepEqual(agentRoute(config),{label:'智能调度 · 百炼',model:'m2'})
  config.coordination.offline=true
  assert.deepEqual(agentRoute(config),{label:'离线',model:'local'})
  config.coordination.offline=false
  config.coordination.mode='local'
  assert.equal(agentRoute(config).label,'Ollama')
  config.coordination.mode='cloud'
  assert.equal(agentRoute(config).model,'m2')
  config.coordination.mode='modelbest'
  assert.equal(agentRoute(config).model,'m1')
  assert.deepEqual(agentRoute(null),{label:'',model:''})
})
test('greeting reflects the device clock, including noon and late night',()=>{
  assert.deepEqual([0,5,12,14,18].map(h=>greeting(h)),['夜深了','早上好','中午好','下午好','晚上好'])
  assert.equal(greeting(10,true),'Good morning')
})
