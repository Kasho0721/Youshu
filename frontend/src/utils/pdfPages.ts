/**
 * 「一页一张发票照片」的 PDF（手机拍照后合成，常见 20–100MB）在浏览器里逐页渲染成压缩 JPG，
 * 再按普通照片交给识别队列：原 PDF 不上传，每页只传几百 KB，也绕开服务器对超大页面尺寸的限制。
 * pdf.js 只在用户选了多页 PDF 时才加载。
 */

export const MAX_SPLIT_PAGES = 100
const LONG_SIDE_PX = 2000
const JPEG_QUALITY = 0.85

type Pdfjs = typeof import('pdfjs-dist')
type PdfDocument = Awaited<ReturnType<Pdfjs['getDocument']>['promise']>

let pdfjsPromise: Promise<Pdfjs> | null = null

function loadPdfjs(): Promise<Pdfjs> {
  if (!pdfjsPromise) {
    // ?worker&url：由 Vite 打包成 .js 的 Worker 地址，不依赖服务器给 .mjs 配对的 MIME 类型；
    // 每个文档由 pdf.js 自建/回收 Worker，打开计页后关闭不影响接下来的渲染
    pdfjsPromise = Promise.all([
      import('pdfjs-dist'),
      import('pdfjs-dist/build/pdf.worker.min.mjs?worker&url'),
    ]).then(([pdfjs, worker]) => {
      pdfjs.GlobalWorkerOptions.workerSrc = worker.default
      return pdfjs
    })
    pdfjsPromise.catch(() => {
      pdfjsPromise = null
    })
  }
  return pdfjsPromise
}

export function isPdfFile(file: File): boolean {
  return file.type === 'application/pdf' || /\.pdf$/i.test(file.name)
}

async function openPdf(file: File): Promise<PdfDocument> {
  const pdfjs = await loadPdfjs()
  const data = new Uint8Array(await file.arrayBuffer())
  return pdfjs.getDocument({ data, isEvalSupported: false }).promise
}

/** 页数；打不开（损坏、加密）时返回 0，由调用方按普通文件处理 */
export async function countPdfPages(file: File): Promise<number> {
  try {
    const doc = await openPdf(file)
    try {
      return doc.numPages
    } finally {
      await doc.destroy()
    }
  } catch {
    return 0
  }
}

function canvasToJpeg(canvas: HTMLCanvasElement): Promise<Blob> {
  return new Promise((resolve, reject) => {
    canvas.toBlob(
      (blob) => (blob ? resolve(blob) : reject(new Error('页面转图片失败'))),
      'image/jpeg',
      JPEG_QUALITY,
    )
  })
}

/**
 * 逐页渲染成 JPG（长边 2000px）。一次只渲染一页并立即释放画布，60 页也不会占太多内存。
 * onProgress(done, total) 用于显示「正在拆分 12 / 62 页」。
 */
export async function renderPdfPages(
  file: File,
  onProgress?: (done: number, total: number) => void,
): Promise<File[]> {
  const doc = await openPdf(file)
  const baseName = file.name.replace(/\.pdf$/i, '')
  const total = Math.min(doc.numPages, MAX_SPLIT_PAGES)
  const pages: File[] = []
  try {
    for (let index = 1; index <= total; index += 1) {
      const page = await doc.getPage(index)
      try {
        const base = page.getViewport({ scale: 1 })
        const scale = Math.min(LONG_SIDE_PX / Math.max(base.width, base.height), 4)
        const viewport = page.getViewport({ scale })
        const canvas = document.createElement('canvas')
        canvas.width = Math.max(1, Math.floor(viewport.width))
        canvas.height = Math.max(1, Math.floor(viewport.height))
        const context = canvas.getContext('2d')
        if (!context) throw new Error('浏览器不支持画布，无法拆分 PDF')
        context.fillStyle = '#ffffff'
        context.fillRect(0, 0, canvas.width, canvas.height)
        // intent: 'print' 不依赖 requestAnimationFrame：用户切到别的标签页时拆分也会继续
        await page.render({ canvasContext: context, viewport, intent: 'print' }).promise
        const blob = await canvasToJpeg(canvas)
        canvas.width = 0
        canvas.height = 0
        pages.push(
          new File([blob], baseName + '-第' + index + '页.jpg', { type: 'image/jpeg' }),
        )
      } finally {
        page.cleanup()
      }
      onProgress?.(index, total)
    }
  } finally {
    await doc.destroy()
  }
  return pages
}
