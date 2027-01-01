import { test, expect, type Page } from '@playwright/test'

const danmuRecord = {
  id: 'dm-1', seq: 1, at: 1767243660, time: '2027-01-01 09:01:00',
  status: 'failed', item_id: '51ccde02b82e53d5ab905ad465ab5dbf',
  series: '葬送的芙莉莲', season: 1, episode: 1, episode_name: '冒险的结束',
  site_id: 'bilibili', comment_id: '779775',
  provider: 'bilibili:779775', message: '弹幕下载失败',
  error: 'HTTP 500: Internal Server Error',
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
    if (path === '/api/image-cache') data = { ok: true, items: [], total: 0 }
    if (path === '/api/about') data = { ok: true, version: 'test' }
    await route.fulfill({ json: data })
  })
}

test('downloads page shows danmu records and refreshes on SSE event', async ({ page }) => {
  await mockBase(page)
  let downloadsCalls = 0
  await page.route('**/api/downloads', async route => {
    downloadsCalls += 1
    await route.fulfill({
      json: {
        ok: true, tasks: [], history: [],
        danmu_history: downloadsCalls >= 2 ? [danmuRecord] : [],
      },
    })
  })
  await page.route('**/api/events', async route => {
    await route.fulfill({
      status: 200,
      headers: { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-cache' },
      body: ': connected\n\nevent: danmu-download\ndata: ' + JSON.stringify(danmuRecord) + '\n\n',
    })
  })

  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()

  await expect(page.getByText('弹幕下载记录', { exact: true })).toBeVisible()
  await expect(page.locator('[data-danmu-status="failed"]')).toBeVisible()
  await expect(page.getByText('葬送的芙莉莲 · S01E01 · 冒险的结束')).toBeVisible()
  await expect(page.getByText('源站 bilibili:779775')).toBeVisible()
  await expect(page.getByText('错误：HTTP 500: Internal Server Error')).toBeVisible()
  expect(downloadsCalls).toBeGreaterThanOrEqual(2)
})
