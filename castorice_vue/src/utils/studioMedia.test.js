import test from 'node:test'
import assert from 'node:assert/strict'
import { createRenderer, reactive } from 'vue'
import { useStudioMedia } from '../composables/useStudioMedia.js'
import { formatStudioDetails, mediaUrl, pollStudioVideo, referenceProblem, studioMode } from './studioMedia.js'

test('reference constraints match image, first-frame, multi-image and edit modes', () => {
  const still = { name: 'frame.PNG' }
  const movie = { name: 'shot.mp4' }
  assert.equal(referenceProblem([still, movie], false), 'format')
  assert.equal(referenceProblem([movie, movie], true), 'videos')
  assert.equal(referenceProblem([movie, ...Array(5).fill(still)], true), 'edit')
  assert.equal(referenceProblem([movie, ...Array(4).fill(still)], true), '')
  assert.equal(referenceProblem(Array(9).fill(still), true), '')
  assert.equal(referenceProblem(Array(4).fill(still), false), 'count')
  assert.equal(referenceProblem([{name:'x.jpg', size:100*1024*1024+1}], false), 'large')
  const image = { type:'image', file_id:'a' }
  assert.equal(studioMode([]), 't2v')
  assert.equal(studioMode([image]), 'i2v')
  assert.equal(studioMode([image, image]), 'r2v')
  assert.equal(studioMode([{type:'video', file_id:'b'}, image]), 'edit')
})

test('history handles old metadata and cannot restore executable URLs', () => {
  assert.equal(formatStudioDetails({ size:'1024*1024', count:1 }), '1024 × 1024 · 1 张')
  assert.equal(formatStudioDetails({ mode:'video', resolution:'720P', ratio:'16:9', duration:-1 }, true), '720P · 16:9 · Auto duration')
  assert.equal(mediaUrl('/uploads/a.png'), '/uploads/a.png')
  assert.equal(mediaUrl('https://example.invalid/result'), 'https://example.invalid/result')
  for (const url of ['data:text/html,markup', 'javascript:void(0)', '//example.invalid/file']) {
    assert.equal(mediaUrl(url), '')
  }
})

test('status polling retries a transient outage, reports progress and returns the output', async t => {
  const statuses = [new Response(null, { status:503 }), Response.json({ status:'RUNNING', progress:'47%' }),
    Response.json({ status:'SUCCEEDED', result:{videos:['/uploads/video.mp4']} })]
  const steps = []
  t.mock.method(globalThis, 'fetch', async url => {
    assert.equal(url, '/api/tasks/a%2Fb')
    return statuses.shift()
  })
  const result = await pollStudioVideo('a/b', new AbortController().signal, (...step) => steps.push(step), async () => {})
  assert.deepEqual(result, ['/uploads/video.mp4'])
  assert.deepEqual(steps, [['RUNNING', 47]])
})

test('failed and aborted requests stop polling', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({status:'FAILED', error:'missing job'}))
  await assert.rejects(pollStudioVideo('job', new AbortController().signal, () => {}, async () => {}), /missing job/)
  const controller = new AbortController()
  const task = pollStudioVideo('job', controller.signal, () => {})
  controller.abort()
  await assert.rejects(task, {name:'AbortError'})
  assert.equal(fetch.mock.callCount(), 1)
})

function createSession(t) {
  let session
  const props = reactive({ active: true })
  const events = []
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({
    setup() {
      session = reactive(useStudioMedia(props, (...args) => events.push(args)))
      return () => null
    }
  })
  app.mount({})
  t.after(() => app.unmount())
  return { props, events, session }
}

test('editing references, generating once across navigation and storing an image record', async t => {
  const { props, session, events } = createSession(t)
  const fetch = t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url === '/api/upload') return Response.json({file_id:'a', type:'image', url:'/uploads/a.png'})
    assert.equal(url, '/api/generate/image')
    assert.deepEqual(JSON.parse(options.body), { prompt:'night', files:['a'], n:1 })
    return Response.json({urls:['/uploads/result.png']})
  })
  await session.attach([new File(['sample'], 'frame.png')])
  const job = session.generate('night', {n:1}, {mode:'image'}, data => data.urls)
  props.active = false
  await session.generate('night', {n:1}, {mode:'image'}, data => data.urls)
  await job
  assert.equal(fetch.mock.callCount(), 2)
  assert.equal(session.busy, false)
  assert.equal(events.filter(([name]) => name === 'generation-complete').length, 1)
  const record = events.find(([name]) => name === 'generation-complete')[1]
  assert.equal(record.refCount, 1)
  assert.deepEqual(record.results, ['/uploads/result.png'])
})

test('a rejected request restores its prompt and a pending model switch blocks submissions', async t => {
  const { props, session } = createSession(t)
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ detail:'sample error' }, {status:400}))
  props.externalDisabled = true
  await session.generate('test', {}, {}, data => data.urls)
  assert.equal(fetch.mock.callCount(), 0)
  props.externalDisabled = false
  await session.generate('test', {}, {}, data => data.urls)
  assert.equal(session.draft, 'test')
  assert.match(session.message, /sample error/)
  assert.equal(session.busy, false)
})
