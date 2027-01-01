import { test, expect, type Page } from '@playwright/test'

const triggeredRecord = {
  id: 'dm-1', seq: 1, at: 1767243660, time: '2027-01-01 09:01:00',
  status: 'triggered', item_id: '51ccde02b82e53d5ab905ad465ab5dbf',
  series: '葬送的芙莉莲', season: 1, episode: 1, episode_name: '冒险的结束',
  site_id: '', comment_id: '', provider: '',
  message: '播放触发弹幕下载检查', error: '', reason: '',
}

const failedRecord = {
  ...triggeredRecord,
  seq: 2, status: 'failed', site_id: 'bilibili', comment_id: '779775',
  provider: 'bilibili:779775', message: '弹幕下载失败',
  error: 'HTTP 500: Internal Server Error',
}

const savedRecord = {
  ...failedRecord,
  seq: 3, status: 'saved', site_id: 'danmuapi', comment_id: '64057',
  provider: 'danmuapi:64057', message: '弹幕下载成功并写入元数据层', error: '',
}

async function mockBase(page: Page) {
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    let data: Record<string, unknown> = { ok: true }
    if (path === '/api/state') data = { ok: true, config: { meta_dir: '/data/user_meta', jellyfin: {}, notify: {}, filter: {}, engine: {} } }
    if (path === '/api/library') data = { ok: true, works: [] }
    if (path === '/api/follow') data = { ok: true, follow: [] }
    if (path === '/api/notifications') data = { ok: true, items: [], unread: 0 }
    if (path === '/api/mounts') data = { ok: true, mounts: [] }
    if (path === '/api/quarters') data = { ok: true, quarters: [] }
    if (path === '/api/meta/job') data = { ok: true, current: null, history: [] }
    if (path === '/api/image-cache/summary') data = { ok: true, exists: true, count: 0, total_bytes: 0 }
    if (path === '/api/image-cache/list') data = { ok: true, items: [], total: 0, count: 0, total_bytes: 0 }
    if (path === '/api/about') data = { ok: true, version: 'test' }
    await route.fulfill({ json: data })
  })
}

async function installEventSource(page: Page) {
  await page.addInitScript(() => {
    class FakeEventSource {
      url: string
      listeners: Record<string, Array<(e: unknown) => void>> = {}
      constructor(url: string) {
        this.url = url
        ;(window as unknown as { __anifinEventSource?: FakeEventSource }).__anifinEventSource = this
      }
      addEventListener(type: string, cb: (e: unknown) => void) {
        (this.listeners[type] = this.listeners[type] || []).push(cb)
      }
      emit(type: string, data?: unknown) {
        ;(this.listeners[type] || []).forEach((fn) => fn({ data: JSON.stringify(data || {}) }))
      }
      close() {}
    }
    ;(window as unknown as { EventSource: typeof FakeEventSource }).EventSource = FakeEventSource
  })
}

async function emitDanmu(page: Page, rec: unknown) {
  await page.waitForFunction(() => !!(window as unknown as { __anifinEventSource?: unknown }).__anifinEventSource)
  await page.evaluate((payload) => {
    const es = (window as unknown as { __anifinEventSource: { emit: (t: string, d?: unknown) => void } }).__anifinEventSource
    es.emit('danmu-download', payload)
  }, rec)
}

test('downloads page folds danmu records after metadata and updates one row in place via SSE', async ({ page }) => {
  await mockBase(page)
  await installEventSource(page)
  let downloadsCalls = 0
  let downloadsData: Record<string, unknown> = {
    ok: true, tasks: [], history: [], danmu_history: [triggeredRecord],
  }
  await page.route('**/api/downloads', async route => {
    downloadsCalls += 1
    await route.fulfill({ json: downloadsData })
  })

  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()

  const danmuBtn = page.getByRole('button', { name: /弹幕下载记录/ })
  await expect(danmuBtn).toHaveAttribute('aria-expanded', 'false')
  await expect(danmuBtn).toContainText('1 条 · SSE 实时刷新')
  await expect(danmuBtn).toContainText('▾')
  await expect(page.locator('[data-danmu-status]')).toHaveCount(0)

  const order = await page.evaluate(() => {
    const all = Array.from(document.querySelectorAll('*'))
    const find = (text: string) => all.find((el) => el.children.length === 0 && (el.textContent || '').trim() === text)
    const meta = find('元数据刷新')
    const danmu = find('弹幕下载记录')
    const cache = find('缓存记录')
    if (!meta || !danmu || !cache) return null
    return {
      metaBeforeDanmu: !!(meta.compareDocumentPosition(danmu) & Node.DOCUMENT_POSITION_FOLLOWING),
      danmuBeforeCache: !!(danmu.compareDocumentPosition(cache) & Node.DOCUMENT_POSITION_FOLLOWING),
    }
  })
  expect(order).toEqual({ metaBeforeDanmu: true, danmuBeforeCache: true })

  await danmuBtn.click()
  await expect(danmuBtn).toHaveAttribute('aria-expanded', 'true')
  await expect(danmuBtn).toContainText('▴')
  await expect(page.locator('[data-danmu-status="triggered"]')).toBeVisible()
  await expect(page.locator('[data-danmu-status]')).toHaveCount(1)
  await expect(page.getByText('葬送的芙莉莲 · S01E01 · 冒险的结束')).toBeVisible()

  const callsBefore = downloadsCalls
  await emitDanmu(page, failedRecord)
  await expect(page.locator('[data-danmu-status="failed"]')).toBeVisible()
  await expect(page.getByText('错误：HTTP 500: Internal Server Error')).toBeVisible()
  await expect(page.locator('[data-danmu-status]')).toHaveCount(1)
  await expect(page.locator('[data-danmu-status="triggered"]')).toHaveCount(0)
  expect(downloadsCalls).toBe(callsBefore)

  await emitDanmu(page, savedRecord)
  await expect(page.locator('[data-danmu-status="saved"]')).toBeVisible()
  await expect(page.getByText('源站 danmuapi:64057')).toBeVisible()
  await expect(page.locator('[data-danmu-status]')).toHaveCount(1)
  await expect(page.getByText('错误：HTTP 500: Internal Server Error')).toHaveCount(0)
  expect(downloadsCalls).toBe(callsBefore)
  await expect(danmuBtn).toContainText('1 条 · SSE 实时刷新')
})

test('danmu records panel shows only the latest 30 entries like cache records', async ({ page }) => {
  await mockBase(page)
  const all = Array.from({ length: 35 }, (_, i) => ({
    ...savedRecord,
    id: 'dm-' + i, seq: 35 - i, item_id: 'item-' + i,
    series: '作品 ' + String(i).padStart(2, '0'), episode: 1,
  }))
  await page.route('**/api/downloads', route => route.fulfill({
    json: { ok: true, tasks: [], history: [], danmu_history: all },
  }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()

  const danmuBtn = page.getByRole('button', { name: /弹幕下载记录/ })
  const cacheBtn = page.getByRole('button', { name: /缓存记录/ })
  await expect(danmuBtn).toHaveAttribute('aria-expanded', 'false')
  await expect(cacheBtn).toHaveAttribute('aria-expanded', 'false')
  await expect(danmuBtn).toContainText('35 条 · SSE 实时刷新')

  await danmuBtn.click()
  await expect(page.locator('[data-danmu-status]')).toHaveCount(30)
  await expect(page.getByText('作品 00')).toBeVisible()
  await expect(page.getByText('作品 34')).toHaveCount(0)
  await expect(page.getByText('仅显示最近 30 条（共 35 条）')).toBeVisible()
})
