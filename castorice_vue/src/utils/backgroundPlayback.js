// Source identity only changes when a new asset is selected. Opacity, cropping,
// motion preferences and application navigation must not recreate the decoder.
export function backgroundSource(settings, bundled) {
  switch (settings.background_mode) {
    case 'default':
      if (bundled) return { mode: 'video', url: '/media/Castorice.mp4' }
      break
    case 'image':
    case 'video':
      if (settings.background_asset) return { mode: settings.background_mode, url: settings.background_asset }
  }
  return { mode: 'none', url: '' }
}

export function shouldPlayBackground({ paused, hidden, pauseHidden, reduced, manual }) {
  return !paused && !(hidden && pauseHidden) && (!reduced || manual)
}

export function backgroundMediaStyle(settings) {
  const radius = Math.max(0, Number(settings.background_blur) || 0)
  return {
    objectFit: settings.background_fit,
    // Do not force a separate offscreen filter pass for the 4K default.
    filter: radius ? `blur(${radius}px)` : 'none',
    '--overscan': `${radius * 2}px`,
  }
}
