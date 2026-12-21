import { cpSync, createReadStream, statSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// pdf.js (the citation viewer) fetches two kinds of data by name while it draws a PDF: Adobe's CMaps,
// for CJK fonts that the PDF does not embed, and the 14 standard fonts. They are served as they are
// under /pdfjs: from node_modules while developing, and copied into the build.
const PDFJS = dirname(createRequire(import.meta.url).resolve('pdfjs-dist/package.json'))
const PDFJS_DATA = /^\/(cmaps|standard_fonts)\/([\w.-]+)$/

function pdfjsData() {
  return {
    name: 'castorice-pdfjs-data',
    configureServer(server) {
      server.middlewares.use('/pdfjs', (req, res, next) => {
        const match = PDFJS_DATA.exec((req.url || '').split('?')[0])
        const file = match && join(PDFJS, match[1], match[2])
        if (!file || !statSync(file, { throwIfNoEntry: false })?.isFile()) return next()
        res.setHeader('Content-Type', 'application/octet-stream')
        createReadStream(file).pipe(res)
      })
    },
    writeBundle(options) {
      for (const folder of ['cmaps', 'standard_fonts']) cpSync(join(PDFJS, folder), join(options.dir, 'pdfjs', folder), { recursive: true })
    },
  }
}

export default defineConfig({
  plugins: [vue({
    // Media under public/ (logo, avatars, intro video, music) is kept out of git.
    // Leave absolute URLs such as /images/logo.png as plain URLs instead of build
    // imports, so a checkout without those files still builds. When the files
    // exist they are served from the same paths, so nothing changes.
    template: { transformAssetUrls: { includeAbsolute: false } },
  }), pdfjsData()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/uploads': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
      '/settings-assets': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      }
    }
  }
})
