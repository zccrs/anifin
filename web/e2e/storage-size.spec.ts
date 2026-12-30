import { test, expect, type Page } from '@playwright/test'
import { fmtSize } from '../src/formatSize'

test('fmtSize picks adaptive units for small files', () => {
  expect(fmtSize(0)).toBe('')
  expect(fmtSize(null)).toBe('')
  expect(fmtSize(512)).toBe('512 B')
  expect(fmtSize(4096)).toBe('4 KB')
  expect(fmtSize(512 * 1024)).toBe('512 KB')
  expect(fmtSize(1024 * 1024 - 1)).toBe('1 MB')
  expect(fmtSize(1.2 * 1024 * 1024)).toBe('1.2 MB')
  expect(fmtSize(1024 ** 3)).toBe('1 GB')
  expect(fmtSize(1.25 * 1024 ** 3)).toBe('1.25 GB')
})

async function mockStorageApi(page: Page) {
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    let data: Record<string, unknown> = { ok: true }
    if (path === '/api/state') data = { ok: true, config: { meta_dir: '/data/user_meta', jellyfin: {}, notify: {}, filter: {}, engine: {} } }
    if (path === '/api/library') data = { ok: true, works: [] }
    if (path === '/api/mounts') data = { ok: true, mounts: [{ id: 'lazycat', fixed: true, name: '懒猫网盘', type: 'local' }] }
    if (path === '/api/meta/storage/layers') data = { ok: true, layers: [] }
    if (path === '/api/downloads') data = { ok: true, tasks: [], history: [] }
    if (path === '/api/notifications') data = { ok: true, items: [], unread: 0 }
    if (path === '/api/quarters') data = { ok: true, quarters: [] }
    if (path === '/api/meta/job') data = { ok: true, current: null, history: [] }
    if (path === '/api/version') data = { ok: true, v: 'test' }
    if (path === '/api/about') data = { ok: true, version: 'test', project: {}, stats: {}, credits: [] }
    await route.fulfill({ json: data })
  })
}

test('storage browser and analysis show KB/MB/B instead of 0 MB', async ({ page }) => {
  await mockStorageApi(page)
  const small = 512 * 1024
  const medium = 1258291 // 1.2 MB
  await page.route('**/api/mount/tree?*', route => route.fulfill({ json: { ok: true, items: [
    { id: 'small.bin', name: '小文件.bin', dir: false, size: small },
    { id: 'medium.bin', name: '中等文件.bin', dir: false, size: medium },
    { id: 'tiny.bin', name: '极小文件.bin', dir: false, size: 512 },
    { id: 'sub', name: '子目录', dir: true },
  ] } }))
  await page.route(url => url.pathname === '/api/meta/storage', route => route.fulfill({ json: {
    ok: true, total_bytes: small + medium,
    layers: [
      { id: 'upper', label: '用户可写元数据', path: '/data/u', bytes: small, files: 1, percent: 28.9 },
      { id: 'image_cache', label: '图片缓存', path: '/data/c', bytes: medium, files: 1, percent: 71.1 },
    ],
  } }))
  await page.route('**/api/image-cache/summary', route => route.fulfill({ json: {
    ok: true, exists: true, count: 2, total_bytes: small + medium, generated_at: 1700000000,
  } }))
  await page.route('**/api/image-cache/list*', route => route.fulfill({ json: {
    ok: true, exists: true, count: 2, total: 2, total_bytes: small + medium, offset: 0, limit: 30, has_more: false,
    items: [
      { path: '动漫/作品/small.webp', relative_path: '动漫/作品/small.webp', size: small, downloaded_at: 1700000100 },
      { path: '动漫/作品/medium.webp', relative_path: '动漫/作品/medium.webp', size: medium, downloaded_at: 1700000050 },
    ],
    generated_at: 1700000001,
  } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '存储', exact: true }).click()
  await page.getByRole('button', { name: /懒猫网盘/ }).first().click()
  await expect(page.getByText('512 KB', { exact: true })).toBeVisible()
  await expect(page.getByText('1.2 MB', { exact: true })).toBeVisible()
  await expect(page.getByText('512 B', { exact: true })).toBeVisible()
  await expect(page.getByText('0 MB', { exact: true })).toHaveCount(0)

  await page.getByRole('button', { name: '存储分析 ›' }).click()
  await expect(page.getByText('1.7 MB', { exact: true })).toBeVisible()
  await expect(page.getByText('512 KB', { exact: true })).toBeVisible()
  await expect(page.getByText('1.2 MB', { exact: true })).toBeVisible()
  await expect(page.getByText('0 MB', { exact: true })).toHaveCount(0)

  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await page.getByRole('button', { name: /缓存记录/ }).click()
  await expect(page.getByText('2 条 · 1.7 MB', { exact: true })).toBeVisible()
  await expect(page.getByText('512 KB', { exact: true })).toBeVisible()
  await expect(page.getByText('1.2 MB', { exact: true })).toBeVisible()
  await expect(page.getByText('0 MB', { exact: true })).toHaveCount(0)
})
