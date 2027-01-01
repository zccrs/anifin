import { test, expect, type Page } from '@playwright/test'

const danmuRecord = {
  id: 'dm-1', seq: 1, at: 1767243660, time: '2027-01-01 09:01:00',
  status: 'failed', item_id: '51ccde02b82e53d5ab905ad465ab5dbf',
  series: '葬送的芙莉莲', season: 1, episode: 1, episode_name: '冒险的结束',
  site_id: 'bilibili', comment_id: '779775',
  provider: 'bilibili:779775', message: '弹幕下载失败',
  error: 'HTTP 500: Internal Server Error',
}

async function mockBase(page: Page, danmu: Record<string, unknown>[] = []) {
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
    if (path === '/api/image-cache') data = { ok: true, items: [], total: 0 }
    if (path === '/api/image-cache/summary') data = { ok: true, exists: false, count: 0, total_bytes: 0 }
    if (path === '/api/about') data = { ok: true, version: 'test' }
    if (path === '/api/downloads') data = { ok: true, tasks: [], history: [], danmu_history: danmu }
    await route.fulfill({ json: data })
  })
}

async function openDownloads(page: Page) {
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
}

test('danmu records collapse by default, follow meta panel, and show latest 30 when expanded', async ({ page }) => {
  const records = Array.from({ length: 35 }, (_, i) => ({
    ...danmuRecord,
    id: 'dm-' + String(i + 1),
    seq: 35 - i,
    item_id: 'item-' + String(i).padStart(3, '0'),
    series: '作品 ' + String(i).padStart(3, '0'),
    episode: i + 1,
    episode_name: '第' + (i + 1) + '集',
  }))
  await mockBase(page, records)
  await page.route('**/api/events', route => route.fulfill({
    status: 200,
    headers: { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-cache' },
    body: ': connected\n\n',
  }))
  await openDownloads(page)

  const btn = page.getByRole('button', { name: /弹幕下载记录/ })
  await expect(btn).toHaveAttribute('aria-expanded', 'false')
  await expect(btn).toContainText('35 条')
  await expect(page.locator('[data-danmu-status]')).toHaveCount(0)

  const y = async (text: string) => {
    const box = await page.getByText(text, { exact: true }).first().boundingBox()
    expect(box).not.toBeNull()
    return box!.y
  }
  const metaY = await y('元数据刷新')
  const danmuY = await y('弹幕下载记录')
  const cacheY = await y('缓存记录')
  const historyY = await y('下载历史')
  expect(metaY).toBeLessThan(danmuY)
  expect(danmuY).toBeLessThan(cacheY)
  expect(cacheY).toBeLessThan(historyY)

  await btn.click()
  await expect(btn).toHaveAttribute('aria-expanded', 'true')
  await expect(page.locator('[data-danmu-status]')).toHaveCount(30)
  await expect(page.getByText('作品 000')).toBeVisible()
  await expect(page.getByText('作品 029')).toBeVisible()
  await expect(page.getByText('作品 030')).toHaveCount(0)
  await expect(page.getByText('仅显示最近 30 条（共 35 条）')).toBeVisible()

  await btn.click()
  await expect(btn).toHaveAttribute('aria-expanded', 'false')
  await expect(page.locator('[data-danmu-status]')).toHaveCount(0)
})

test('danmu-download SSE updates the existing entry in place without adding rows', async ({ page }) => {
  await mockBase(page, [danmuRecord])
  await page.addInitScript(() => {
    class FakeEventSource {
      url: string
      onopen: (() => void) | null = null
      listeners: Record<string, Array<(e: unknown) => void>> = {}
      constructor(url: string) {
        this.url = url
        const w = window as unknown as { __anifinEventSource?: FakeEventSource }
        w.__anifinEventSource = this
      }
      addEventListener(type: string, cb: (e: unknown) => void) {
        (this.listeners[type] = this.listeners[type] || []).push(cb)
      }
      emit(type: string, data?: unknown) {
        const ev = data === undefined ? {} : { data: JSON.stringify(data) }
        ;(this.listeners[type] || []).forEach((fn) => fn(ev))
      }
      close() {}
    }
    const w = window as unknown as { EventSource: typeof FakeEventSource }
    w.EventSource = FakeEventSource
  })
  await openDownloads(page)

  const btn = page.getByRole('button', { name: /弹幕下载记录/ })
  await expect(btn).toContainText('1 条')
  await btn.click()
  await expect(page.locator('[data-danmu-status="failed"]')).toHaveCount(1)
  await expect(page.getByText('葬送的芙莉莲 · S01E01 · 冒险的结束')).toBeVisible()
  await expect(page.getByText('源站 bilibili:779775')).toBeVisible()
  await expect(page.getByText('错误：HTTP 500: Internal Server Error')).toBeVisible()

  await page.waitForFunction(() => {
    const w = window as unknown as { __anifinEventSource?: unknown }
    return !!w.__anifinEventSource
  })
  await page.evaluate((rec) => {
    const w = window as unknown as { __anifinEventSource: { emit: (type: string, data: unknown) => void } }
    w.__anifinEventSource.emit('danmu-download', {
      ...rec,
      seq: 2,
      time: '2027-01-01 09:02:00',
      status: 'saved',
      site_id: 'danmuapi',
      comment_id: '64057',
      provider: 'danmuapi:64057',
      message: '弹幕下载成功',
      error: '',
    })
  }, danmuRecord)

  await expect(btn).toContainText('1 条')
  await expect(page.locator('[data-danmu-status]')).toHaveCount(1)
  await expect(page.locator('[data-danmu-status="saved"]')).toHaveCount(1)
  await expect(page.locator('[data-danmu-status="failed"]')).toHaveCount(0)
  await expect(page.getByText('源站 danmuapi:64057')).toBeVisible()
  await expect(page.getByText('弹幕下载成功')).toBeVisible()
  await expect(page.getByText('错误：HTTP 500: Internal Server Error')).toHaveCount(0)
})
