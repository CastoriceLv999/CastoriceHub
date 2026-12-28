// Mirror the backend's mode and reference limits before uploading anything.
export function studioMode(refs) {
  if (refs.some(r => r.type === 'video')) return 'edit'
  return refs.length > 1 ? 'r2v' : refs.length ? 'i2v' : 't2v'
}

export function studioFileType(file) {
  if (file?.file_id && ['image', 'video'].includes(file.type)) return file.type
  const name = file?.name || file?.filename || ''
  if (/\.(png|jpe?g|gif|webp|bmp)$/i.test(name)) return 'image'
  if (/\.(mp4|avi|mov|mkv|webm)$/i.test(name)) return 'video'
  return ''
}

export function referenceProblem(files, video) {
  const types = files.map(studioFileType)
  if (types.some(type => !type || (!video && type !== 'image'))) return 'format'
  if (files.some(f => f.size > 100 * 1024 * 1024)) return 'large'
  const videos = types.filter(t => t === 'video').length
  if (videos > 1) return 'videos'
  if (videos && files.length > 5) return 'edit'
  return files.length > (video ? 9 : 3) ? 'count' : ''
}

export function mediaUrl(url) {
  if (typeof url !== 'string') return ''
  const value = url.trim()
  // Results can be local uploads, generated HTTPS URLs, or in-memory previews.
  return /^(?:\/(?![\/\\])|https?:\/\/|blob:https?:\/\/|data:image\/(?:jpeg|png|gif|webp|bmp);base64,)/i.test(value)
    ? value : ''
}

export function formatStudioDetails(item, english) {
  const images = item.count || item.results?.length
  const seconds = item.duration === -1 ? (english ? 'Auto duration' : '智能时长')
    : item.duration ? item.duration + (english ? 's' : ' 秒') : ''
  const ratio = item.ratio === 'adaptive' ? (english ? 'Auto ratio' : '自适应') : item.ratio
  const video = item.mode === 'video' || !!item.resolution
  return (video ? [item.resolution, ratio, seconds]
    : [item.size?.replace?.('*', ' × '), images && images + (english ? (images === 1 ? ' image' : ' images') : ' 张')])
    .filter(Boolean).join(' · ')
}

export async function requestStudio(url, options) {
  const response = await fetch(url, options)
  const data = await response.json().catch(() => null)
  if (!response.ok || !data) {
    const detail = data?.detail
    const message = Array.isArray(detail) ? detail.map(e => e.msg).join(' · ') : detail
    throw new Error(typeof message === 'string' ? message : 'HTTP ' + response.status)
  }
  return data
}

function waitForPoll(ms, signal) {
  return new Promise((resolve, reject) => {
    const stop = () => { clearTimeout(timer); reject(signal.reason) }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', stop)
      resolve()
    }, ms)
    signal.addEventListener('abort', stop, { once: true })
  })
}

export async function pollStudioVideo(id, signal, onStatus, wait = waitForPoll) {
  for (let attempt = 0; attempt < 60; attempt++) {
    signal.throwIfAborted()
    await wait(attempt < 10 ? 3000 : attempt < 20 ? 5000 : 8000, signal)
    signal.throwIfAborted()
    let data
    try {
      data = await requestStudio('/api/tasks/' + encodeURIComponent(id), { signal })
    } catch (error) {
      // Retrying the idempotent status lookup must never submit a new billable task.
      if (signal.aborted || attempt === 59) throw error
      continue
    }
    if (data.status === 'SUCCEEDED') return data.result?.videos || []
    if (['FAILED', 'CANCELED', 'CANCELLED'].includes(data.status)) throw new Error(data.error || data.status)
    const value = Number.parseFloat(data.progress)
    onStatus(data.status, Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : null)
  }
  return null
}
