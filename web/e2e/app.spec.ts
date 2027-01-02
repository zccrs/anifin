import { test, expect, type Locator, type Page } from '@playwright/test'
import { env } from 'node:process'

declare global {
  interface Window { __copied?: string }
}

const work = {
  id: 'demo1', title: '测试作品', path: '动漫/2024年-冬季番/测试作品',
  year: 2024, rating: '8.5', plot: '用于界面测试的作品简介', episodes: 1,
  seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集' }] }],
}

async function mockApi(page: Page, failFollow = false) {
  let follows: any[] = []
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    let data: any = { ok: true }
    if (path === '/api/state') data = { ok: true, config: { meta_dir: '/data/user_meta', jellyfin: {}, notify: {}, filter: {}, engine: {} } }
    if (path === '/api/library') data = { ok: true, works: [work] }
    if (path === '/api/work') data = { ok: true, work }
    if (path === '/api/follow') data = { ok: true, follow: follows }
    if (path === '/api/channels') data = { ok: true, channels: [
      { id: 'mikan_cn', name: '蜜柑计划（国内）', available: true, recommended: true, groups: [{ name: '测试字幕组', count: 3, score: 90 }] },
      { id: 'dmhy', name: '动漫花园 DMHY', available: true, groups: [{ name: 'DMHY 字幕组', count: 2, score: 80 }] },
      { id: 'src:demo', name: '自定义来源 · 测试源', available: true, groups: [{ name: '测试源字幕组', count: 1, score: 70 }] },
      { id: 'bilibili', name: '哔哩哔哩', available: false },
    ] }
    if (path === '/api/follow/start') {
      if (failFollow) data = { ok: false, error: '用户库已存在' }
      else { follows = [{ id: work.id, name: work.title, channels: ['mikan'] }]; data = { ok: true, follow: follows } }
    }
    if (path === '/api/notifications') data = { ok: true, items: [], unread: 0 }
    if (path === '/api/downloads') data = { ok: true, tasks: [], history: [] }
    if (path === '/api/mounts') data = { ok: true, mounts: [{id:'lazycat',fixed:true,name:'懒猫网盘',type:'local'}] }
    if (path === '/api/quarters') data = { ok: true, quarters: [] }
    if (path === '/api/meta/job') data = { ok: true, current: null, history: [] }
    if (path === '/api/version') data = { ok: true, v: 'test' }
    if (path === '/api/about') data = { ok: true, version: '1.0.12', project: { name: 'Anifin', package: 'cloud.lazycat.app.anifin', description: '项目介绍测试文案', repo: 'https://github.com/zccrs/anifin', meta_repo: 'https://github.com/zccrs/anifin-meta', releases: 'https://github.com/zccrs/anifin/releases', issues: 'https://github.com/zccrs/anifin/issues' }, stats: { works: 1753, episodes: 25177, quarters: 21, cast_works: 946, cast_records: 19146, avatars: 3298 }, credits: [{ name: 'Liquid Glass 控件库', detail: 'MIT' }] }
    await route.fulfill({ json: data })
  })
}

test('stream mode is saved and explains fallback', async ({ page }) => {
  await mockApi(page)
  let saved: any
  await page.route('**/api/config', async route => {
    saved = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true, config: saved } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await expect(page.getByLabel('视频传输模式')).toHaveValue('direct')
  await expect(page.getByText('元数据目录（OverlayFS 合并视图）')).toHaveCount(0)
  await expect(page.getByLabel('收藏/追番默认下载范围')).toHaveCount(0)
  await expect(page.getByText(/网盘要求凭据或无法验证时自动使用代理/)).toBeVisible()
  await page.getByLabel('视频传输模式').selectOption('proxy')
  await page.getByRole('button', { name: '保存设置' }).click()
  await expect.poll(() => saved?.stream_mode).toBe('proxy')
})

test('placeholder wait timeout saves without vod mode setting', async ({ page }) => {
  await mockApi(page)
  let saved: { vod_mode?: string; timing?: Record<string, unknown> } | undefined
  await page.route('**/api/config', async route => {
    saved = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true, config: saved } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  const media = page.locator('#set-jellyfin')
  await expect(media.getByLabel('点播模式')).toHaveCount(0)
  await expect(media.getByText(/等待真实视频/)).toHaveCount(0)
  await expect(media.getByLabel('占位等待超时（秒）')).toHaveValue('3')
  await expect(media.getByText('过了这个时间还没取到真实视频就返回占位 HLS 流；0 表示不等待。')).toBeVisible()
  await expect(media.getByText(/两种点播模式/)).toHaveCount(0)
  await expect(media.getByLabel('HLS 真实就绪处理')).toHaveValue('endlist')
  await media.getByLabel('占位等待超时（秒）').fill('7')
  await page.getByRole('button', { name: '保存设置' }).click()
  await expect.poll(() => saved?.timing?.placeholder_wait_seconds).toBe(7)
  expect(saved?.vod_mode).toBeUndefined()
})

test('hls ready mode defaults to endlist and saves continue', async ({ page }) => {
  await mockApi(page)
  let saved: { placeholder_hls_ready_mode?: string } | undefined
  await page.route('**/api/config', async route => {
    saved = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true, config: saved } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  const media = page.locator('#set-jellyfin')
  await expect(media.getByLabel('HLS 真实就绪处理')).toHaveValue('endlist')
  await expect(page.getByText(/提示后结束：真实视频就绪后保持转圈画面与字幕提示「视频已就绪，请重新点击播放」，占位清单不追加 ENDLIST/)).toBeVisible()
  await expect(page.getByText(/续播：用 ffmpeg 把真实视频切成 2s TS 分片并在同一清单追加 DISCONTINUITY/)).toBeVisible()
  await media.getByLabel('HLS 真实就绪处理').selectOption('continue')
  await page.getByRole('button', { name: '保存设置' }).click()
  await expect.poll(() => saved?.placeholder_hls_ready_mode).toBe('continue')
})

test('danmu settings live in built-in media service panel', async ({ page }) => {
  await mockApi(page)
  let saved: { danmu?: { enabled?: boolean; server_url?: string; allowed_platforms?: string } } | undefined
  await page.route('**/api/config', async route => {
    saved = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true, config: saved } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await expect(page.locator('#set-danmu')).toHaveCount(0)
  const panel = page.locator('#set-jellyfin')
  const toggle = panel.getByRole('switch', { name: '启用 danmu_api 弹幕' })
  await expect(toggle).not.toBeChecked()
  await expect(panel.getByLabel('danmu_api 地址')).toHaveValue('https://danmu-api.zccrs.heiyu.space')
  await expect(panel.getByLabel('允许的平台（可选）')).toHaveValue('')
  await toggle.click()
  await panel.getByLabel('danmu_api 地址').fill('https://danmu.example/api')
  await panel.getByLabel('允许的平台（可选）').fill('platform1,platform2')
  await page.getByRole('button', { name: '保存设置' }).click()
  await expect.poll(() => saved?.danmu?.enabled).toBe(true)
  expect(saved?.danmu).toEqual({ enabled: true, server_url: 'https://danmu.example/api', allowed_platforms: 'platform1,platform2' })
})

test('merged media settings keep legacy values and search only built-in media service', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/state', route => route.fulfill({ json: { ok: true, config: {
    meta_dir: '/data/user_meta', jellyfin: {}, notify: {}, filter: {}, engine: {},
    timing: { placeholder_wait_seconds: 17 },
    danmu: { enabled: true, server_url: 'https://danmu.example/legacy', allowed_platforms: 'platform1,platform2' },
  } } }))
  let saved: { timing?: Record<string, unknown>; danmu?: Record<string, unknown> } | undefined
  await page.route('**/api/config', async route => {
    saved = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true, config: saved } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await expect(page.getByRole('checkbox', { name: '高级选项' })).not.toBeChecked()
  const panel = page.locator('#set-jellyfin')
  await expect(panel.getByLabel('点播模式')).toHaveCount(0)
  await expect(panel.getByLabel('占位等待超时（秒）')).toHaveValue('17')
  await expect(panel.getByRole('switch', { name: '启用 danmu_api 弹幕' })).toBeChecked()
  await expect(panel.getByLabel('danmu_api 地址')).toHaveValue('https://danmu.example/legacy')
  await expect(panel.getByLabel('允许的平台（可选）')).toHaveValue('platform1,platform2')
  await page.getByLabel('默认追番检查间隔（分钟）').fill('121')
  await page.getByRole('button', { name: '保存设置' }).click()
  await expect.poll(() => saved).toBeTruthy()
  expect(saved?.timing?.placeholder_wait_seconds).toBe(17)
  expect(saved?.danmu).toEqual({ enabled: true, server_url: 'https://danmu.example/legacy', allowed_platforms: 'platform1,platform2' })
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('弹幕')
  await expect(page.getByRole('button', { name: /内置媒体服务/ })).toBeVisible()
  await expect(page.getByRole('button', { name: /^弹幕/ })).toHaveCount(0)
  await page.getByRole('button', { name: /内置媒体服务/ }).click()
  await expect(panel).toBeVisible()
})

test('onboarding probes and applies git mirror', async ({ page }) => {
  await mockApi(page)
  let saved: unknown
  await page.route('**/api/meta/sync/probe', route => route.fulfill({ json: {
    ok: true,
    recommended: 'ghproxy',
    results: [
      { id: 'github', label: 'GitHub 官方', ok: true, ms: 180, error: '' },
      { id: 'ghproxy', label: 'gh-proxy.com 加速', ok: true, ms: 40, error: '' },
      { id: 'ghfast', label: 'ghfast.top 加速', ok: false, ms: 6000, error: '超时' },
      { id: 'kkgithub', label: 'kkgithub 镜像', ok: false, ms: 300, error: 'remote error' },
      { id: 'ghproxynet', label: 'ghproxy.net 加速', ok: true, ms: 120, error: '' },
    ],
  }}))
  await page.route('**/api/config', async route => {
    saved = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true, config: { meta_sync: { mirror: 'ghproxy' } } } })
  })
  await page.goto('/')
  const guide = page.getByRole('dialog')
  await expect(guide).toBeVisible()
  await guide.getByRole('button', { name: '第 4 步，探测 git 加速源' }).click()
  await expect(guide.getByRole('heading', { name: '探测 git 加速源' })).toBeVisible()
  await guide.getByRole('button', { name: '探测加速源' }).click()
  await expect(guide.getByRole('radio', { name: /gh-proxy\.com 加速/ })).toBeChecked()
  await expect(guide.getByText('可用 · 40 ms')).toBeVisible()
  await expect(guide.getByText('不可用：超时')).toBeVisible()
  await guide.getByRole('button', { name: '应用' }).click()
  await expect.poll(() => saved).toEqual({ meta_sync: { mirror: 'ghproxy' } })
  await expect(guide.getByRole('status')).toContainText('已应用：gh-proxy.com 加速')
})

test('onboarding explains jellyfin player setup and jumps to settings', async ({ page }) => {
  await mockApi(page)
  await page.goto('/')
  const guide = page.getByRole('dialog')
  await expect(guide).toBeVisible()
  await guide.getByRole('button', { name: '第 7 步，用播放器观看' }).click()
  await expect(guide.getByRole('heading', { name: '用播放器观看' })).toBeVisible()
  for (const node of ['打开设置', '新建媒体用户', '复制服务地址', '播放器登录']) {
    await expect(guide.getByText(node, { exact: true })).toBeVisible()
  }
  await expect(guide.locator('.onboarding-detail').first()).toContainText('设置 → 内置媒体服务')
  await expect(guide.locator('.onboarding-detail').first()).toContainText('复制用户名')
  await expect(guide.locator('.onboarding-detail').first()).toContainText('复制密码')
  await expect(guide.getByText(new URL(page.url()).origin + '/jellyfin')).toBeVisible()
  await guide.getByRole('button', { name: '去设置配置' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('#set-jellyfin')).toBeVisible()
})

test('first visit guide, navigation, persistence and help replay', async ({ page }) => {
  await mockApi(page)
  await page.goto('/')
  const guide = page.getByRole('dialog', { name: '认识 Anifin' })
  await expect(guide).toBeVisible()
  await expect(guide.getByRole('button', { name: '上一步' })).toBeDisabled()
  await guide.getByRole('button', { name: '下一步' }).click()
  await expect(page.getByRole('heading', { name: '准备存储' })).toBeFocused()
  await page.getByRole('button', { name: '上一步' }).click()
  await page.getByRole('button', { name: '第 9 步，接收更新通知' }).click()
  await page.getByRole('button', { name: '前往设置' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await page.reload()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await page.getByRole('button', { name: /关于/ }).click()
  await page.getByRole('button', { name: '重新打开入门指南' }).click()
  await expect(page.getByRole('heading', { name: '认识 Anifin' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('follow dialog uses configured source channels', async ({ page }) => {
  await mockApi(page)
  let sent: any
  await page.route('**/api/follow/start', async route => {
    sent = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true } })
  })
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  const startBtn = page.getByRole('button', { name: '开始追番', exact: true })
  await expect(startBtn).toHaveClass(/\bgbtn\b/)
  await startBtn.click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByText(/总集数 < 30 集时自动下载已有历史/)).toBeVisible()
  const select = dialog.getByLabel('搜索推荐渠道')
  await expect(select.locator('option', { hasText: '哔哩哔哩' })).toBeDisabled({ timeout: 15000 })
  await select.selectOption('dmhy')
  await select.selectOption('src:demo')
  await dialog.getByRole('button', { name: '开始追番' }).click()
  await expect.poll(() => sent?.channels).toEqual(['src:demo'])
})

test('follow dialog lists Bilibili UP groups separately and persists the selected UP', async ({ page }) => {
  // Functional assertions only: keep the glass dialog's entrance transition off so Playwright's
  // actionability waits do not stall on software-rendered frames on slow CI runners.
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await mockApi(page)
  let followBody: any
  let prefBody: any
  await page.route('**/api/channels*', route => route.fulfill({ json: { ok: true, channels: [
    { id: 'bilibili', name: '哔哩哔哩（大会员）', available: true, note: '本地已有 52 条 B站来源',
      expected_eps: 52, target_eps: 52, groups: [
        { name: 'B站', group: 'B站', source: 'bilibili', up: 'Iris艾莉丝',
          selection_key: 'bilibili|B站|Iris艾莉丝', count: 29, score: 0,
          expected_eps: 52, target_eps: 52, complete: false, recommended: true },
        { name: 'B站', group: 'B站', source: 'bilibili', up: '默默爱分享',
          selection_key: 'bilibili|B站|默默爱分享', count: 23, score: 0,
          expected_eps: 52, target_eps: 52, complete: false },
      ] },
  ] } }))
  await page.route('**/api/follow/start', async route => {
    followBody = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true } })
  })
  await page.route('**/api/follow/source_pref', async route => {
    prefBody = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true } })
  })
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  await page.getByRole('button', { name: '开始追番', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByText('UP主：Iris艾莉丝')).toBeVisible()
  await expect(dialog.getByText('UP主：默默爱分享')).toBeVisible()
  await expect(dialog.getByText('缺 23 集')).toBeVisible()
  // Both UP groups render their own selectable option; reduced motion keeps the option's
  // geometry stable without waiting on the dialog's entrance transition.
  const upOptions = dialog.getByRole('button', { name: /UP主：/ })
  await expect(upOptions).toHaveCount(2)
  const selectedUp = dialog.getByRole('button', { name: /UP主：默默爱分享/ })
  await expect(selectedUp).toBeVisible()
  await selectedUp.click()
  await dialog.getByRole('button', { name: '开始追番' }).click()
  await expect.poll(() => followBody?.up).toBe('默默爱分享')
  await expect.poll(() => followBody?.group).toBe('B站')
  await expect.poll(() => prefBody?.up).toBe('默默爱分享')
  await expect.poll(() => prefBody?.group).toBe('B站')
})

test('notification list displays each notification arrival time', async ({ page }) => {
  await mockApi(page)
  const ts = 1798676078
  await page.route('**/api/notifications', route => route.fulfill({
    json: { ok: true, items: [{ id: ts * 1000, ts, title: '到达时间测试', body: '通知正文', read: false }], unread: 1 },
  }))
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '通知' }).click()
  const expected = await page.evaluate((seconds) => {
    const date = new Date(seconds * 1000)
    const pad = (value: number) => String(value).padStart(2, '0')
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
  }, ts)
  await expect(page.getByText(expected, { exact: true })).toBeVisible()
})

test('retry shows an immediate download placeholder and replaces it with the backend task', async ({ page }) => {
  const liveBase = env.ANIFIN_SSE_LIVE_TEST_BASE || ''
  await mockApi(page)
  let queued = false
  if (liveBase) {
    await page.route('**/api/**', route => {
      const path = new URL(route.request().url()).pathname
      return ['/api/downloads', '/api/work/download_episode', '/api/events'].includes(path)
        ? route.continue()
        : route.fallback()
    })
  } else {
    await page.route('**/api/downloads', route => route.fulfill({ json: { ok: true, tasks: [], history: queued
      ? [{ work: 'demo1', work_name: '测试作品', season: 1, ep: 1, status: 'queued', at: Date.now() / 1000 }]
      : [{ work: 'demo1', work_name: '测试作品', season: 1, ep: 1, status: 'failed', error: '测试失败', at: Date.now() / 1000 }] } }))
    await page.route('**/api/work/download_episode', async route => {
      await new Promise(resolve => setTimeout(resolve, 1200))
      queued = true
      await route.fulfill({ json: { ok: true } })
    })
  }
  await page.goto(liveBase || '/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  const historyGroup = page.getByRole('button', { name: /测试作品.*1 条/ })
  await expect(historyGroup).toBeVisible()
  await historyGroup.click()
  const historyRow = page.getByTestId('download-history-row').first()
  await expect(historyRow).toHaveCount(1)
  const retry = historyRow.getByRole('button', { name: '重试', exact: true })
  await expect(retry).toBeVisible()
  const triggerStartedAt = Date.now()
  await historyRow.evaluate((el) => { (window as any).__downloadHistoryRow = el })
  const placeholderMs = await page.evaluate(() => new Promise<number>((resolve, reject) => {
    const started = performance.now()
    const observer = new MutationObserver(() => {
      if (document.body.innerText.includes('查找片源中…')) {
        observer.disconnect()
        resolve(performance.now() - started)
      }
    })
    observer.observe(document.body, { childList: true, subtree: true, characterData: true })
    const row = document.querySelector('[data-testid="download-history-row"]')
    const button = Array.from(row?.querySelectorAll('button') || []).find((node) => node.textContent?.trim() === '重试') as HTMLButtonElement | undefined
    if (!button) { observer.disconnect(); reject(new Error('retry button is missing')); return }
    button.click()
    if (document.body.innerText.includes('查找片源中…')) { observer.disconnect(); resolve(performance.now() - started) }
    setTimeout(() => { observer.disconnect(); reject(new Error('placeholder row did not render')) }, 1000)
  }))
  expect(placeholderMs).toBeLessThan(200)
  console.log(`download placeholder DOM render: ${placeholderMs.toFixed(1)} ms`)
  await expect(page.getByTestId('download-history-row')).toHaveCount(1)
  await expect(page.getByText(/第1集 · S01E01/)).toBeVisible()
  await expect(historyRow).toContainText('已找到片源，准备下载', { timeout: 3000 })
  await expect(historyRow).not.toContainText('查找片源中…')
  expect(await page.evaluate(() => (window as any).__downloadHistoryRow === document.querySelector('[data-testid="download-history-row"]'))).toBe(true)
  console.log(`backend task replaced placeholder in ${(Date.now() - triggerStartedAt).toFixed(1)} ms`)
})

test('successful season-source request clears its placeholder when no server row matches', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/work?id=*', route => route.fulfill({ json: { ok: true, work: {
    ...work,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集', sources: [
      { source: 'dmhy', group: '测试字幕组', title: '测试字幕组 - S01E01 1080p' },
    ] }] }],
  } } }))
  await page.route('**/api/work/download_source', async route => {
    await new Promise(resolve => setTimeout(resolve, 600))
    await route.fulfill({ json: { ok: true, added: 1 } })
  })
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  await page.getByRole('button', { name: /视频来源 可下载 1 个来源/ }).click()
  await expect(page.getByText('测试字幕组', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '下载', exact: true }).last().click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await expect(page.getByRole('button', { name: /测试作品.*1 条/ })).toBeVisible()
  await expect(page.getByText('测试字幕组')).toBeVisible()
  await expect(page.getByText('暂无记录')).toBeVisible({ timeout: 3000 })
  await expect(page.getByRole('button', { name: /测试作品.*1 条/ })).toHaveCount(0)
})

test('download page retries a coalesced SSE refresh after becoming visible', async ({ page }) => {
  await mockApi(page)
  let downloadsRequests = 0
  page.on('request', request => {
    if (new URL(request.url()).pathname === '/api/downloads') downloadsRequests += 1
  })
  await page.addInitScript(() => {
    ;(window as any).__testHidden = false
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => !!(window as any).__testHidden })
    ;(window as any).__testEventSource = null
    ;(window as any).EventSource = class {
      listeners: Record<string, Function[]> = {}
      constructor() { (window as any).__testEventSource = this }
      addEventListener(name: string, fn: Function) { (this.listeners[name] ||= []).push(fn) }
      close() {}
      emit(name: string) { for (const fn of this.listeners[name] || []) fn({ data: '{}' }) }
    }
  })
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await expect.poll(() => downloadsRequests).toBeGreaterThan(0)
  const baseline = downloadsRequests
  await page.evaluate(() => {
    ;(window as any).__testHidden = true
    ;(window as any).__testEventSource.emit('change')
  })
  await page.waitForTimeout(150)
  expect(downloadsRequests).toBe(baseline)
  await page.evaluate(() => {
    ;(window as any).__testHidden = false
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect.poll(() => downloadsRequests).toBeGreaterThan(baseline)
})

test('source download displays API error details after clearing its placeholder', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/work?id=*', route => route.fulfill({ json: { ok: true, work: {
    ...work,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集', sources: [
      { source: 'dmhy', group: '测试字幕组', title: '测试字幕组 - S01E01 1080p' },
    ] }] }],
  } } }))
  await page.route('**/api/work/download_source', route => route.fulfill({ json: { ok: false, error: '站点拒绝请求：需要刷新来源' } }))
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  await page.getByRole('button', { name: /视频来源 可下载 1 个来源/ }).click()
  await expect(page.getByText('测试字幕组', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '下载', exact: true }).last().click()
  await expect(page.getByText('下载失败：站点拒绝请求：需要刷新来源')).toBeVisible()
})

test('follow dialog removes the local source list and marks downloaded groups', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/work?id=*', route => route.fulfill({ json: { ok: true, work: {
    ...work,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集', file: 'TestGroup - S01E01.strm', groups: ['测试字幕组'] }] }],
  } } }))
  let polls = 0
  await page.addInitScript(() => {
    ;(window as any).__sourceEventSources = []
    ;(window as any).EventSource = class {
      listeners: Record<string, Function[]> = {}
      constructor() { (window as any).__sourceEventSources.push(this) }
      addEventListener(name: string, fn: Function) { (this.listeners[name] ||= []).push(fn) }
      close() {}
      emit(name: string, data: any) { for (const fn of this.listeners[name] || []) fn({ data: JSON.stringify(data) }) }
    }
  })
  const running = { task_id: 'sr-current', work_id: work.id, status: 'running', running: true, seq: 10, total: 4, done: 1, current: '测试来源' }
  await page.route('**/api/work/sources/refresh', route => route.fulfill({ json: { ok: true, task_id: running.task_id, task: running } }))
  await page.route('**/api/work/sources/task?*', async route => {
    polls += 1
    if (polls === 1) await new Promise(resolve => setTimeout(resolve, 1500))
    const task = polls === 1
      ? { ...running, seq: 9, done: 0 }
      : polls === 2
        ? { ...running, seq: 11, running: false, status: 'done', done: 4, updated: 3 }
        : { ...running, seq: 10, done: 2 }
    return route.fulfill({ json: { ok: true, task } })
  })
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  await page.clock.install()
  await page.getByRole('button', { name: '开始追番', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByText('本地已保存的来源')).toHaveCount(0)
  await expect(dialog.getByText(/等 \d+ 组来源/)).toHaveCount(0)
  await expect(dialog.getByRole('status').filter({ hasText: /正在刷新来源|已更新 \d+ 条/ })).toContainText(/正在刷新来源 \d+\/\d+|已更新 \d+ 条/)
  await expect(dialog.getByRole('button', { name: /测试字幕组.*本地已有 1 集/ })).toBeVisible()
  await page.clock.runFor(900)
  await expect.poll(() => polls).toBeGreaterThanOrEqual(1)
  await page.clock.runFor(900)
  await expect.poll(() => polls).toBeGreaterThanOrEqual(2)
  await expect(dialog.getByRole('status').filter({ hasText: '已更新 3 条' })).toContainText('已更新 3 条', { timeout: 5000 })
  await new Promise(resolve => setTimeout(resolve, 1600))
  await expect(dialog.getByRole('status').filter({ hasText: '已更新 3 条' })).toContainText('已更新 3 条')
  await page.evaluate(() => {
    const es = (window as any).__sourceEventSources[0]
    es.emit('source-refresh', { ...({ task_id: 'old-task', work_id: 'demo1', status: 'done', running: false, seq: 100, updated: 99 }) })
    es.emit('source-refresh', { task_id: 'sr-current', work_id: 'another-work', status: 'running', running: true, seq: 12, done: 0 })
    es.emit('source-refresh', { task_id: 'sr-current', work_id: 'demo1', status: 'running', running: true, seq: 10, done: 0 })
  })
  await expect(dialog.getByRole('status').filter({ hasText: '已更新 3 条' })).toContainText('已更新 3 条')
})

test('detail source panel marks groups whose downloaded videos are present', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/work?id=*', route => route.fulfill({ json: { ok: true, work: {
    ...work,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集', file: 'TestGroup - S01E01.strm', groups: ['测试字幕组'], sources: [{ source: 'mikan_cn', group: '测试字幕组', episode: 1 }] }] }],
  } } }))
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  await page.getByRole('button', { name: /视频来源/ }).first().click()
  await expect(page.getByText('测试字幕组').first()
    .locator('xpath=ancestor::div[contains(@class,"rounded-xl")][1]')
    .getByText('本地已有 1 集', { exact: true })).toBeVisible()
})

test('follow dialog replaces source refresh polling and clears it when closed', async ({ page }) => {
  await mockApi(page)
  let refreshCalls = 0
  const polls: Record<string, number> = { t1: 0, t2: 0 }
  const runningTask = (id: string) => ({
    task_id: id, work_id: work.id, status: 'running', running: true, seq: 1, total: 2, done: 0, current: '测试来源',
  })
  await page.route('**/api/work/sources/refresh', route => {
    refreshCalls += 1
    const id = refreshCalls === 1 ? 't1' : 't2'
    return route.fulfill({ json: { ok: true, task_id: id, task: runningTask(id) } })
  })
  await page.route('**/api/work/sources/task?*', route => {
    const id = new URL(route.request().url()).searchParams.get('task_id') || ''
    polls[id] = (polls[id] || 0) + 1
    return route.fulfill({ json: { ok: true, task: runningTask(id) } })
  })
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByText('测试作品', { exact: true }).first().click()
  await page.clock.install()
  await page.locator('button[aria-expanded]', { hasText: '视频来源' }).click()
  await page.clock.runFor(1000)
  await expect.poll(() => polls.t1).toBeGreaterThan(0)
  await page.getByRole('button', { name: '开始追番', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('status').filter({ hasText: '正在刷新来源 0/2' })).toBeVisible()
  await page.clock.runFor(1000)
  await expect.poll(() => polls.t2).toBeGreaterThan(0)
  const t1Before = polls.t1
  const t2Before = polls.t2
  await page.clock.runFor(2000)
  await expect.poll(() => polls.t2).toBeGreaterThan(t2Before)
  expect(polls.t1).toBe(t1Before)
  await dialog.getByRole('button', { name: '开始追番' }).click()
  await expect(dialog).toHaveCount(0)
  const afterClose = { ...polls }
  await page.clock.runFor(3000)
  await new Promise(resolve => setTimeout(resolve, 200))
  expect(polls.t1).toBe(afterClose.t1)
  expect(polls.t2).toBe(afterClose.t2)
})

test('skip guide and inspect navigation, search, theme and notifications', async ({ page }) => {
  await mockApi(page)
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  const html = page.locator('html')
  const themeBefore = await html.getAttribute('data-theme')
  await page.getByRole('button', { name: '切换主题' }).click()
  await expect(html).not.toHaveAttribute('data-theme', themeBefore || '')
  await expect(html).toHaveAttribute('data-theme', /light|dark/)
  await expect(html).not.toHaveAttribute('data-sweep')
  await page.getByRole('button', { name: '通知' }).click()
  await expect(page.getByText('暂无通知')).toBeVisible()
  await page.getByRole('button', { name: '全部已读' }).click()
  await page.getByRole('button', { name: '关闭通知' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await expect(page.getByText('测试作品', { exact: true }).first()).toBeVisible()
  await page.getByRole('button', { name: '取消搜索' }).click()
  for (const name of ['追番', '下载', '存储', '设置', '首页']) {
    await page.getByRole('radio', { name, exact: true }).click()
  }
})

test('follow dialog reports errors and supports retry', async ({ page }) => {
  await mockApi(page, true)
  await page.goto('/')
  await page.getByRole('button', { name: '跳过指南' }).click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  await page.getByRole('button', { name: '开始追番', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: '开始追番' }).click()
  await expect(page.getByRole('dialog').getByRole('alert')).toHaveText('追番失败：用户库已存在')
  await expect(page.getByRole('dialog')).toBeVisible()
})

test('local destination requires a working downloader', async ({page}) => {
  await mockApi(page)
  await page.route('**/api/video-tree?*', route => {
    const path = new URL(route.request().url()).searchParams.get('path')
    return route.fulfill({json:{ok:true,items:path === '/' ? [{path:'/懒猫网盘',name:'懒猫网盘'},{path:'/115网盘',name:'115网盘'}] : path === '/懒猫网盘' ? [{path:'/懒猫网盘/下载',name:'下载'}] : []}})
  })
  await page.route('**/api/video-target', route => route.fulfill({json:{ok:false,error:'懒猫下载器不可用'}}))
  await page.goto('/')
  await page.getByRole('button', {name:'跳过指南'}).click()
  await expect(page.getByLabel('打开 Jellyfin')).toHaveCount(0)
  await page.getByRole('radio', {name:'设置',exact:true}).click()
  await expect(page.getByText(/webdav/i)).toHaveCount(0)
  const group = page.getByRole('group',{name:'视频存储目录',exact:true})
  await expect(page.getByRole('group',{name:'下载器保存目录'})).toHaveCount(0)
  await group.getByText('选择…').click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button',{name:'懒猫网盘',exact:true}).click()
  await dialog.getByRole('button',{name:'下载',exact:true}).click()
  await expect(dialog.getByText('/懒猫网盘/下载')).toBeVisible()
  await dialog.getByText('使用此目录').click()
  await expect(dialog).toBeHidden()
  await expect(group.getByRole('button',{name:'/懒猫网盘/下载'})).toBeVisible()
  await page.getByRole('button',{name:'检查并保存视频目录'}).click()
  await expect(page.getByText('懒猫下载器不可用')).toBeVisible()
  await page.route('**/api/video-target', route => route.fulfill({json:{ok:true,target:{path:'/下载'}}}))
  await page.getByRole('button',{name:'检查并保存视频目录'}).click()
})

test('storage shows three metadata layers', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/meta/storage/layers', route => route.fulfill({ json: { ok: true, layers: [
    { id: 'upper', label: '用户可写元数据', path: '/data/.anifin-overlay/upper', description: '用户修改、追番和下载 STRM 持久化目录' },
    { id: 'image_cache', label: '图片缓存', path: '/data/.anifin-image-cache', description: '临时数据写入层：按需下载的图片缓存，FUSE 命中才落盘，按设置的保留天数自动清理' },
    { id: 'git', label: 'Git 元数据工作树', path: '/data/meta-git/worktree', description: '单一只读 Git lower' },
  ] } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '存储', exact: true }).click()
  await expect(page.getByText('三层从上层到底层排列：用户可写 → 图片缓存（临时写入） → git 只读，越底层越在下面')).toBeVisible()
})

test('mount names and filter defaults', async ({page}) => {
  await mockApi(page)
  await page.goto('/')
  await page.getByRole('button', {name:'跳过指南'}).click()
  await page.getByRole('radio',{name:'存储',exact:true}).click()
  await expect(page.getByText('懒猫网盘',{exact:true})).toBeVisible()
  await expect(page.getByText('/懒猫网盘',{exact:true})).toHaveCount(0)
  await page.getByRole('radio',{name:'设置',exact:true}).click()
  await expect(page.getByRole('button',{name:/夸克网页扫码登录|重新网页扫码/})).toHaveCount(0)
  const switches = ['过滤儿童剧','过滤 R18'].map(name => page.getByRole('switch',{name}))
  for (const sw of switches) await expect(sw).toBeChecked()
  const [a,b] = await Promise.all(switches.map(sw => sw.boundingBox()))
  expect(a!.y).toBeCloseTo(b!.y,0)
  await page.getByRole('button',{name:'挂载向导',exact:true}).click()
  const next = page.getByRole('button',{name:'下一步'})
  await next.click()
  const field = page.getByPlaceholder(/挂载名称/)
  await field.fill('电影/动画')
  await expect(next).toBeDisabled()
  await field.fill('电影')
  await expect(next).toBeEnabled()
  await next.click()
  const loginSelect = page.getByLabel('登录端')
  await expect(loginSelect.locator('option')).toHaveText(['网页版', '安卓 App', 'iOS App', 'TV 版', '微信小程序', '支付宝小程序', '115 青春版'])
  await expect(page.getByText(/固定网页取码|按该端取码/)).toHaveCount(0)
})

test('segment scan appears only on followed detail and in follow menu', async ({page}) => {
  await mockApi(page)
  await page.route('**/api/follow', route => route.fulfill({
    json: {ok:true, follow:[{id:work.id,name:work.title,channels:['mikan_cn'],work}]}
  }))
  await page.goto('/')
  await page.getByRole('button', {name:'跳过指南'}).click()
  await page.getByRole('radio',{name:'设置',exact:true}).click()
  await expect(page.getByRole('button',{name:'扫描片头片尾'})).toHaveCount(0)
  await page.getByRole('radio',{name:'追番',exact:true}).click()
  await page.getByText('测试作品', {exact:true}).first().click({button:'right'})
  await expect(page.getByText('扫描片头片尾')).toBeVisible()
})

test('detail follow entry sits above title outside management menu', async ({page}) => {
  await mockApi(page)
  let followed = false
  await page.route('**/api/follow', route => route.fulfill({
    json: {ok:true, follow: followed ? [{id:work.id,name:work.title,channels:['mikan_cn'],work}] : []}
  }))
  await page.goto('/')
  await page.getByRole('button',{name:'跳过指南'}).click()
  await page.getByText('测试作品', {exact:true}).first().click()
  const startBtn = page.getByRole('button',{name:'开始追番',exact:true})
  await expect(startBtn).toBeVisible()
  await expect(startBtn).toHaveClass(/\bgbtn\b/)
  const manageBtn = page.getByRole('button',{name:/管理/})
  const pillStyle = (loc: Locator) => loc.evaluate(el => {
    const s = getComputedStyle(el)
    return {
      color: s.color,
      background: s.backgroundColor,
      borderColor: s.borderTopColor,
      borderWidth: s.borderTopWidth,
      boxShadow: s.boxShadow,
      backdropFilter: s.backdropFilter || (s as any).webkitBackdropFilter,
    }
  })
  const lightFollow = await pillStyle(startBtn)
  expect(lightFollow).toEqual(await pillStyle(manageBtn))
  expect(lightFollow.background).toBe('rgba(255, 255, 255, 0.62)')
  expect(lightFollow.backdropFilter).toContain('blur(18px)')
  expect(lightFollow.boxShadow).toContain('inset')
  await page.getByRole('button',{name:'切换主题'}).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  const darkFollow = await pillStyle(startBtn)
  expect(darkFollow).toEqual(await pillStyle(manageBtn))
  expect(darkFollow.background).toBe('rgba(24, 26, 34, 0.38)')
  expect(darkFollow.backdropFilter).toContain('blur(18px)')
  expect(darkFollow.boxShadow).toContain('inset')
  await page.getByRole('button',{name:'切换主题'}).click()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  const title = page.getByRole('heading',{name:'测试作品',exact:true})
  const [btnBox, titleBox] = await Promise.all([startBtn.boundingBox(), title.boundingBox()])
  expect(btnBox!.y).toBeLessThan(titleBox!.y)
  await manageBtn.click()
  await expect(page.getByRole('button',{name:'开始追番',exact:true})).toHaveCount(1)
  followed = true
  await page.reload()
  await page.getByText('测试作品', {exact:true}).first().click()
  await expect(page.getByText('已追番', {exact:true})).toBeVisible()
  await expect(page.getByRole('button',{name:'开始追番',exact:true})).toHaveCount(0)
})

test('copy built-in media service address', async ({page}) => {
  await mockApi(page)
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {value: {writeText: async (text: string) => { (window as any).__copied = text }}})
  })
  await page.goto('/')
  await page.getByRole('button',{name:'跳过指南'}).click()
  await page.getByRole('radio',{name:'设置',exact:true}).click()
  await page.getByRole('button',{name:'复制服务地址'}).click()
  expect(await page.evaluate(() => (window as any).__copied)).toBe(new URL(page.url()).origin + '/jellyfin')
})

test('timing settings save daily schedule and request timeouts', async ({ page }) => {
  await mockApi(page)
  let saved: any
  await page.route('**/api/config', async route => {
    saved = route.request().postDataJSON()
    await route.fulfill({ json: { ok: true, config: saved } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await page.getByLabel('追番调度模式').selectOption('daily')
  await page.getByLabel('每日执行时间').fill('22:45')
  await page.getByLabel('时区', { exact: true }).fill('Asia/Shanghai')
  await page.getByLabel('追番自动下载历史阈值（集）').fill('20')
  await expect(page.getByText(/总集数小于 20 集时追番自动下载已有历史/)).toBeVisible()
  await page.getByRole('checkbox', {name:'高级选项'}).check()
  await expect(page.getByText('季度番剧库（新番点播）')).toHaveCount(0)
  await expect(page.getByText('评分源（可选）')).toHaveCount(0)
  await expect(page.getByText('TMDB API Key')).toHaveCount(0)
  await expect(page.getByText('OMDb API Key')).toHaveCount(0)
  await expect(page.getByText('Bangumi Token')).toHaveCount(0)
  await expect(page.getByText('后台检查与延迟')).toBeVisible()
  await expect(page.getByLabel('计划任务轮询间隔')).toHaveCount(0)
  await expect(page.locator('#set-timing').getByLabel('占位等待超时（秒）')).toHaveCount(0)
  await expect(page.locator('#set-jellyfin').getByLabel('占位等待超时（秒）')).toBeVisible()
  await page.getByLabel('收藏转移重试间隔').fill('240')
  await page.getByLabel('下载后片头片尾扫描延迟').fill('15')
  await page.getByLabel('普通网络请求', { exact: true }).fill('48')
  await page.getByRole('button', { name: '保存设置' }).click()
  await expect.poll(() => saved?.engine?.daily_time).toBe('22:45')
  expect(saved.engine.schedule_mode).toBe('daily')
  expect(saved.engine.timezone).toBe('Asia/Shanghai')
  expect(saved.engine.follow_history_threshold).toBe(20)
  expect(saved.timing.network_seconds).toBe(48)
  expect(saved.timing.pending_retry_seconds).toBe(240)
  expect(saved.timing.segment_delay_seconds).toBe(15)
  expect(saved.timing.placeholder_wait_seconds).toBe(3)
  expect(saved.timing.scheduler_poll_seconds).toBeUndefined()
})

test('detail shows cast, source candidates and episode rating', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/work?*', async route => {
    await route.fulfill({ json: { ok: true, work: {
      ...work, actors: [{ name: '演员甲', role: '角色甲' }],
      seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集', rating: '8.4',
        sources: [{ source: 'mikan', group: '测试片源', release_title: '测试片源', score: 42 }], default_index: 0 }] }]
    } } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', { exact: true }).first().click()
  await expect(page.getByText('演员甲')).toBeVisible()
  await expect(page.getByText('视频来源', { exact: true })).toBeVisible()
  await expect(page.getByText('★ 8.4')).toBeVisible()
  await expect(page.getByRole('button', {name: '查看第1集视频信息'}).getByText('★ 8.4')).toBeVisible()
  await expect(page.getByRole('button', {name: '纠错 · S1 E1'})).toHaveClass(/bottom-2/)
  await page.getByRole('button', { name: /^视频来源/ }).click()
  await expect(page.getByText(/测试片源/)).toBeVisible()
})

test('detail episode without thumb falls back to work poster', async ({ page }) => {
  await mockApi(page)
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64')
  await page.route('**/api/img*', route => route.fulfill({ status: 200, contentType: 'image/png', body: png }))
  await page.route('**/api/work?*', route => route.fulfill({ json: { ok: true, work: {
    ...work, has_poster: true, poster: 'poster.jpg', poster_v: 'pv1',
    seasons: [{ season: 1, episodes: [
      { ep: 1, name: '第一集' },
      { ep: 2, name: '第二集', thumb: 'Season 01/S01E02-thumb.webp', thumb_v: 'tv2' },
    ] }],
  } } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', { exact: true }).first().click()
  await expect(page.getByRole('button', { name: '查看第1集视频信息' }).locator('img'))
    .toHaveAttribute('src', /poster\.jpg&v=pv1/)
  await expect(page.getByRole('button', { name: '查看第2集视频信息' }).locator('img'))
    .toHaveAttribute('src', /S01E02-thumb\.webp&v=tv2/)
})

test('settings explain timers and send assistant test', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ok: true, connected: true, online: true } }))
  let sent = false
  await page.route('**/api/assistant/test', route => {
    sent = true
    return route.fulfill({ json: { ok: true, sent: false, message: '消息已加入 MCP 待办，请让小龙猫读取待办并确认' } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await page.getByRole('checkbox', {name:'高级选项'}).check()
  await expect(page.getByText('每日模式按所选时区执行，停机错过后会在当天恢复时补查。下载进度由事件与必要兜底任务触发检查。')).toBeVisible()
  await page.getByRole('button', { name: '测试小龙猫联动' }).click()
  await expect.poll(() => sent).toBe(true)
  await expect(page.getByText(/消息已加入 MCP 待办/)).toBeVisible()
})

test('assistant connection shows waiting, reasons and manual check', async ({ page }) => {
  await mockApi(page)
  let status: Record<string, unknown> = { ok: true, connected: true, online: true, status: 'online', probe_timeout: 180, waiting: false, pending_probe: null }
  let pings = 0
  await page.route('**/api/assistant/status', route => route.fulfill({ json: status }))
  await page.route('**/api/assistant/ping', route => {
    pings += 1
    return route.fulfill({ json: { ok: true, sent: true, endpoint: true, deadline: 999 } })
  })
  const openAssistant = async () => {
    await page.goto('/')
    const skip = page.getByRole('button', { name: '跳过指南' })
    if (await skip.isVisible()) await skip.click()
    await page.getByRole('radio', { name: '设置', exact: true }).click()
  }
  await openAssistant()
  await expect(page.getByText(/平时无通信不会自动离线/)).toBeVisible()
  await page.getByRole('button', { name: '检查连接' }).click()
  await expect.poll(() => pings).toBeGreaterThan(0)
  await expect(page.getByText('已向小龙猫发送连接检查，等待回应…')).toBeVisible()

  status = { ok: true, connected: true, online: true, status: 'online', probe_timeout: 180, waiting: true,
    pending_probe: { kind: 'check', remaining: 120, deadline: 999, expired: false } }
  await openAssistant()
  await expect(page.getByText(/连接检查已发送，等待回应…/)).toBeVisible()
  await expect(page.getByRole('button', { name: '等待回应…' })).toBeDisabled()

  status = { ok: true, connected: false, online: false, status: 'offline', offline_reason: 'check_no_response',
    probe_timeout: 180, waiting: false, pending_probe: null }
  await openAssistant()
  await expect(page.getByText(/连接检查发出后等待 3 分钟无回应，已视为断开/)).toBeVisible()

  status = { ok: true, connected: false, online: false, status: 'offline', offline_reason: 'message_no_response',
    probe_timeout: 180, waiting: false, pending_probe: null }
  await openAssistant()
  await expect(page.getByText(/向小龙猫发送消息后等待 3 分钟无回应，已视为断开/)).toBeVisible()
})

test('video picker creates and enters a virtual directory', async ({ page }) => {
  await mockApi(page)
  let created = false
  await page.route('**/api/video-tree?*', route => {
    const path = new URL(route.request().url()).searchParams.get('path')
    return route.fulfill({ json: { ok: true, items: path === '/' ? [{ name: '懒猫网盘', path: '/懒猫网盘' }] : [] } })
  })
  await page.route('**/api/video-directory/create', route => {
    const body = route.request().postDataJSON()
    created = body.path === '/懒猫网盘' && body.name === '新视频'
    return route.fulfill({ json: { ok: true, path: '/懒猫网盘/新视频' } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await page.getByRole('group', { name: '视频存储目录', exact: true }).getByText('选择…').click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: '懒猫网盘', exact: true }).click()
  await dialog.getByRole('button', { name: '新建目录' }).click()
  await dialog.getByLabel('新目录名称').fill('新视频')
  await dialog.getByRole('button', { name: '创建并进入' }).click()
  await expect.poll(() => created).toBe(true)
  await expect(dialog.getByText('/懒猫网盘/新视频')).toBeVisible()
})


test('about page explains jellyfin player setup, copies address and jumps to settings', async ({ page }) => {
  await mockApi(page)
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (text: string) => { window.__copied = text } } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await page.getByRole('button', { name: /关于/ }).click()
  const section = page.locator('section', { hasText: '用 Jellyfin 播放器观看' })
  await expect(section.getByRole('heading', { name: '用 Jellyfin 播放器观看' })).toBeVisible()
  await expect(section).toContainText('设置 → 内置媒体服务')
  await expect(section).toContainText('新建媒体用户')
  await expect(section).toContainText('复制用户名')
  await expect(section).toContainText('复制密码')
  await expect(section).toContainText('添加服务器')
  await expect(section).toContainText(new URL(page.url()).origin + '/jellyfin')
  await section.getByRole('button', { name: '复制服务地址' }).click()
  expect(await page.evaluate(() => window.__copied)).toBe(new URL(page.url()).origin + '/jellyfin')
  await section.getByRole('button', { name: '去设置' }).click()
  await expect(page.locator('#set-jellyfin')).toBeVisible()
})

test('help page shows project info and stats', async ({ page }) => {
  await mockApi(page)
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '设置', exact: true }).click()
  await page.getByRole('button', { name: /关于/ }).click()
  await expect(page.getByRole('heading', { name: '项目介绍' })).toBeVisible()
  await expect(page.getByText('项目介绍测试文案')).toBeVisible()
  await expect(page.getByRole('heading', { name: '项目成绩' })).toBeVisible()
  await expect(page.getByText('1,753')).toBeVisible()
  await expect(page.getByRole('link', { name: /项目地址/ })).toHaveAttribute('href', 'https://github.com/zccrs/anifin')
  await expect(page.getByRole('heading', { name: '致谢与许可' })).toBeVisible()
  await expect(page.getByText('Liquid Glass 控件库 · MIT')).toBeVisible()
})

test('official platforms have attributed links', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/work?*', route => route.fulfill({json: {ok: true, work: {
    ...work, platforms: [{name: '测试平台', url: 'https://example.org/watch', regions: ['TW']}]
  }}}))
  await page.goto('/')
  const skip = page.getByRole('button', {name: '跳过指南'})
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', {exact: true}).first().click()
  await expect(page.getByText('正版观看平台')).toBeVisible()
  await page.locator('summary', { hasText: '正版观看平台' }).click()
  await expect(page.getByRole('link', {name: /测试平台/})).toHaveAttribute('href', 'https://example.org/watch')
  await expect(page.getByText(/平台链接来源：bangumi-data/)).toBeVisible()
})

test('download history displays size and provider', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/downloads', route => route.fulfill({json: {ok: true, tasks: [], history: [
    {status: 'done', work: 'demo1', work_name: '测试作品', season: 1, ep: 1,
     download_type: '115', size_bytes: 1048576, at: 1700000000}
  ]}}))
  await page.goto('/')
  const skip = page.getByRole('button', {name: '跳过指南'})
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', {name: '下载', exact: true}).click()
  await page.getByRole('button', {name: /测试作品/}).click()
  await expect(page.getByText('115 离线', {exact: true})).toBeVisible()
  await expect(page.getByText(/1 MB/).first()).toBeVisible()
})


test('settings input keeps focus and value across status polling', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/assistant/status', route => route.fulfill({json: {ok: true, connected: false, at: Date.now()}}))
  await page.goto('/')
  const skip = page.getByRole('button', {name: '跳过指南'})
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', {name: '设置', exact: true}).click()
  const input = page.getByLabel('默认追番检查间隔（分钟）')
  await expect(input).toBeVisible()
  await input.click()
  await input.fill('240')
  await expect(input).toBeFocused()
  // Settings polls /api/assistant/status every 4s; input must stay mounted and focused.
  await page.waitForTimeout(4500)
  await expect(input).toBeFocused()
  await expect(input).toHaveValue('240')
})

const multiWork = {
  ...work, episodes: 5, season_number: 2, season_label: '第二季',
  seasons: [
    { season: 2, episodes: [{ ep: 1, name: '第二季第一集' }, { ep: 2, name: '第二季第二集' }, { ep: 3, name: '第二季第三集' }] },
    { season: 1, episodes: [{ ep: 1, name: '第一季第一集' }, { ep: 2, name: '第一季第二集' }] },
  ],
  season_episode_counts: { '1': 2, '2': 3 },
}

test('follow card counts only the current season and sorts detail season options', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [multiWork] } }))
  await page.route('**/api/work?*', route => route.fulfill({ json: { ok: true, work: multiWork } }))
  await page.route('**/api/follow', route => route.fulfill({ json: { ok: true, follow: [{ id: 'demo1', name: '测试作品', channels: ['mikan_cn'], work: multiWork }] } }))
  await page.route('**/api/follow/timeline', route => route.fulfill({ json: { ok: true, current_quarter: '2024年-冬季番', entries: [
    { id: 'demo1', name: '测试作品', added: 1, work: multiWork, quarters: [{ quarter: '2024年-冬季番', weekday: null, air_start: '', seasons: [2] }] },
  ] } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '追番', exact: true }).click()
  await expect(page.getByText('3 集', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('5 集', { exact: true })).toHaveCount(0)
  const quarterSection = page.locator('section', { hasText: '24年一月' })
  await quarterSection.getByText('测试作品', { exact: true }).click()
  const select = page.getByLabel('季度切换')
  await expect(select).toHaveValue('c:demo1:2')
  const values = await select.locator('option').evaluateAll((els) => els.map((e) => (e as HTMLOptionElement).value))
  expect(values).toEqual(['c:demo1:1', 'c:demo1:2'])
  await expect(page.getByRole('button', { name: /第二季第一集/ })).toBeVisible()
})

test('detail falls back to the first season when the requested season is missing', async ({ page }) => {
  await mockApi(page)
  let seasonDownload: any
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [multiWork] } }))
  await page.route('**/api/work?*', route => route.fulfill({ json: { ok: true, work: multiWork } }))
  await page.route('**/api/follow', route => route.fulfill({ json: { ok: true, follow: [{ id: 'demo1', name: '测试作品', channels: ['mikan_cn'], work: multiWork }] } }))
  await page.route('**/api/follow/timeline', route => route.fulfill({ json: { ok: true, current_quarter: '2024年-冬季番', entries: [
    { id: 'demo1', name: '测试作品', added: 1, work: multiWork, quarters: [{ quarter: '2024年-冬季番', weekday: null, air_start: '', seasons: [9] }] },
  ] } }))
  await page.route('**/api/follow/season_download', route => { seasonDownload = route.request().postDataJSON(); return route.fulfill({ json: { ok: true } }) })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '追番', exact: true }).click()
  const quarterSection = page.locator('section', { hasText: '24年一月' })
  await quarterSection.getByText('测试作品', { exact: true }).click()
  await expect(page.getByLabel('季度切换')).toHaveValue('c:demo1:1')
  await expect(page.getByRole('button', { name: /第一季第一集/ })).toBeVisible()
  await page.getByRole('button', { name: /管理/ }).click()
  await page.getByRole('button', { name: '检查更新', exact: true }).click()
  await expect.poll(() => seasonDownload?.season).toBe(1)
})

test('follow dialog defaults to best complete group and follows channel changes', async ({ page }) => {
  await mockApi(page)
  let sent: { channels?: string[]; group?: string } | undefined
  await page.route('**/api/channels*', route => route.fulfill({ json: { ok: true, channels: [
    { id: 'mikan_cn', name: '蜜柑计划（国内）', available: true, recommended: true,
      target_eps: 12, groups: [{ name: '完整低分组', count: 12, score: 80, complete: true }] },
    { id: 'dmhy', name: '动漫花园 DMHY', available: true, target_eps: 12,
      groups: [
        { name: '残缺高分组', count: 1, score: 200, complete: false },
        { name: '完整最高分组', count: 12, score: 90, complete: true },
      ] },
  ] } }))
  await page.route('**/api/follow/start', route => {
    sent = route.request().postDataJSON()
    return route.fulfill({ json: { ok: true } })
  })
  await page.route('**/api/follow/source_pref', route => route.fulfill({ json: { ok: true } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await page.getByRole('textbox', { name: '搜索番剧' }).fill('测试作品')
  await page.getByRole('button', { name: /测试作品/ }).last().click()
  await page.getByRole('button', { name: '开始追番', exact: true }).click()
  const dialog = page.getByRole('dialog')
  const select = dialog.getByLabel('搜索推荐渠道')
  await expect(select).toHaveValue('dmhy')
  await expect(dialog.getByRole('button', { name: /完整最高分组/ })).toContainText('推荐')
  await expect(dialog.getByRole('button', { name: /残缺高分组/ })).not.toContainText('推荐')
  await select.selectOption('mikan_cn')
  await expect(dialog.getByRole('button', { name: /完整低分组/ })).toContainText('推荐')
  await dialog.getByRole('button', { name: '开始追番' }).click()
  await expect.poll(() => sent?.channels).toEqual(['mikan_cn'])
  expect(sent?.group).toBe('完整低分组')
})

test('follow source preference uses the selected detail season', async ({ page }) => {
  await mockApi(page)
  let pref: any
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [multiWork] } }))
  await page.route('**/api/work?*', route => route.fulfill({ json: { ok: true, work: multiWork } }))
  await page.route('**/api/channels*', route => route.fulfill({ json: { ok: true, channels: [
    { id: 'mikan_cn', name: '蜜柑计划（国内）', available: true, recommended: true, groups: [{ name: '测试字幕组', count: 3, score: 90 }] },
  ] } }))
  await page.route('**/api/follow/start', route => route.fulfill({ json: { ok: true } }))
  await page.route('**/api/follow/source_pref', route => { pref = route.request().postDataJSON(); return route.fulfill({ json: { ok: true } }) })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', { exact: true }).first().click()
  await page.getByLabel('季度切换').selectOption('c:demo1:2')
  await page.getByRole('button', { name: '开始追番', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: /开始追番/ }).click()
  await expect.poll(() => pref?.season).toBe(2)
  expect(pref?.group).toBe('测试字幕组')
})

test('download history group key and title use the same effective season', async ({ page }) => {
  await mockApi(page)
  const seriesWork = { ...multiWork, series_id: 'series-demo' }
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [seriesWork] } }))
  await page.route('**/api/downloads', route => route.fulfill({ json: { ok: true, tasks: [], history: [
    { status: 'done', work: 'demo1', work_name: '测试作品', season: 1, ep: 1, at: 1700000100 },
    { status: 'done', work: 'demo1', work_name: '测试作品', season: 1, ep: 2, at: 1700000200 },
  ] } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  const group = page.getByRole('button', { name: /测试作品 第二季/ })
  await expect(group).toBeVisible()
  await expect(page.getByRole('button', { name: /测试作品 第1季/ })).toHaveCount(0)
  await group.click()
  await expect(page.getByText(/第2集/)).toBeVisible()
})

test('follow card shows current season episodes for 相反的你和我 instead of total 50', async ({ page }) => {
  await mockApi(page)
  const s2 = {
    id: 'seihantai-s2', title: '相反的你和我 第二季', series_id: 'series-seihantai',
    season_number: 2, season_label: '第二季', episodes: 50,
    seasons: [{ season: 1, episodes: Array.from({ length: 13 }, (_, i) => ({ ep: i + 1, name: '第' + (i + 1) + '集' })) }],
    season_episode_counts: { '1': 12, '2': 13 },
  }
  const s1 = {
    id: 'seihantai-s1', title: '相反的你和我 第一季', series_id: 'series-seihantai',
    season_number: 1, season_label: '第一季', episodes: 50,
    seasons: [{ season: 1, episodes: Array.from({ length: 12 }, (_, i) => ({ ep: i + 1, name: '第' + (i + 1) + '集' })) }],
    season_episode_counts: { '1': 12, '2': 13 },
  }
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [s1, s2] } }))
  await page.route('**/api/work?*', route => route.fulfill({ json: { ok: true, work: s2 } }))
  await page.route('**/api/follow', route => route.fulfill({ json: { ok: true, follow: [
    { id: s2.id, name: s2.title, channels: ['mikan_cn'], work: s2 },
  ] } }))
  await page.route('**/api/follow/timeline', route => route.fulfill({ json: { ok: true, current_quarter: '2026年-夏季番', entries: [
    { id: s2.id, name: s2.title, added: 1, work: s2, quarters: [{ quarter: '2026年-夏季番', weekday: null, air_start: '', seasons: [2] }] },
  ] } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '追番', exact: true }).click()
  await expect(page.getByText('13 集', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('50 集', { exact: true })).toHaveCount(0)
  await expect(page.getByText('25 集', { exact: true })).toHaveCount(0)
})

test('rapid detail season switching keeps the last selected season and sibling work', async ({ page }) => {
  await mockApi(page)
  const s2 = {
    id: 's2', title: '测试作品 第二季', series_id: 'sid-demo',
    season_number: 2, season_label: '第二季', episodes: 3,
    seasons: [
      { season: 2, episodes: [{ ep: 1, name: '第二季第一集' }, { ep: 2, name: '第二季第二集' }, { ep: 3, name: '第二季第三集' }] },
      { season: 1, episodes: [{ ep: 1, name: '第一季第一集' }, { ep: 2, name: '第一季第二集' }] },
    ],
    season_episode_counts: { '1': 2, '2': 3 },
  }
  const s3 = {
    id: 's3', title: '测试作品 第三季', series_id: 'sid-demo',
    season_number: 3, season_label: '第三季', episodes: 1,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '单季第三季第一集' }] }],
    season_episode_counts: { '1': 1 },
  }
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [s3, s2] } }))
  await page.route('**/api/work?*', route => {
    const id = new URL(route.request().url()).searchParams.get('id')
    return route.fulfill({ json: { ok: true, work: id === 's3' ? s3 : s2 } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品 第二季', { exact: true }).first().click()
  const select = page.getByLabel('季度切换')
  await expect(select).toHaveValue('c:s2:1')
  await select.selectOption('c:s2:2')
  await select.selectOption('c:s2:1')
  await select.selectOption('c:s2:2')
  await expect(select).toHaveValue('c:s2:2')
  await expect(page.getByRole('button', { name: /第二季第一集/ })).toBeVisible()
  await select.selectOption('w:s3')
  await expect(page.getByRole('button', { name: /单季第三季第一集/ })).toBeVisible()
  await expect(page.getByLabel('季度切换')).toHaveValue('c:s3:1')
  const back = await page.getByLabel('季度切换').locator('option').evaluateAll((els) => els.map((e) => (e as HTMLOptionElement).value))
  expect(back).toEqual(['c:s3:1', 'w:s2'])
  await page.getByLabel('季度切换').selectOption('w:s2')
  await expect(page.getByLabel('季度切换')).toHaveValue('c:s2:1')
  await expect(page.getByRole('button', { name: /第一季第一集/ })).toBeVisible()
  await expect(page.getByRole('button', { name: /单季第三季第一集/ })).toHaveCount(0)
})

test('detail season switch falls back to explicit series_title when series_id is missing', async ({ page }) => {
  await mockApi(page)
  const fourth = {
    id: 'mortal-s4', title: '凡人修仙传 第四季', series_title: '凡人修仙传',
    season_number: 4, season_label: '第四季', episodes: 1,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第四季第一集' }] }],
  }
  const fifth = {
    id: 'mortal-s5', title: '凡人修仙传 第五季', series_title: '凡人修仙传',
    season_number: 5, season_label: '第五季', episodes: 1,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第五季第一集' }] }],
  }
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [fourth, fifth] } }))
  await page.route('**/api/work?*', route => {
    const id = new URL(route.request().url()).searchParams.get('id')
    return route.fulfill({ json: { ok: true, work: id === fifth.id ? fifth : fourth } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText(fourth.title, { exact: true }).first().click()
  const select = page.getByLabel('季度切换')
  await expect(select).toHaveValue('c:mortal-s4:1')
  await expect(select.locator('option')).toContainText(['凡人修仙传 第四季', '凡人修仙传 第五季'])
  await select.selectOption('w:mortal-s5')
  await expect(page.getByRole('button', { name: /第五季第一集/ })).toBeVisible()
})

test('home shows loading skeleton until startup and library are ready', async ({ page }) => {
  await mockApi(page)
  let startupReady = false
  let libraryReleased = false
  const libraryGate = Promise.withResolvers<void>()
  await page.route('**/api/startup', route => route.fulfill({ json: {
    ok: true, state: startupReady ? 'ready' : 'initializing',
  } }))
  await page.route('**/api/library*', async route => {
    if (!libraryReleased) await libraryGate.promise
    await route.fulfill({ json: { ok: true, works: [], scanning: false } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  const loading = page.getByRole('status', { name: '正在加载番剧' })
  const emptyText = page.getByText('还没有番剧。请检查元数据是否已完成同步。')
  await expect(loading).toBeVisible()
  expect(await loading.locator('.skeleton-shimmer').count()).toBeGreaterThan(10)
  await expect(emptyText).toHaveCount(0)
  libraryReleased = true
  libraryGate.resolve()
  await page.waitForTimeout(300)
  await expect(loading).toBeVisible()
  await expect(emptyText).toHaveCount(0)
  startupReady = true
  await expect(emptyText).toBeVisible({ timeout: 7000 })
  await expect(loading).toHaveCount(0)
})

test('home card keeps shimmer until poster img loads', async ({ page }) => {
  await mockApi(page)
  const posterWork = { ...work, has_poster: true, poster: 'poster.jpg', poster_v: 'pv1' }
  await page.route('**/api/library*', route => route.fulfill({ json: { ok: true, works: [posterWork], scanning: false } }))
  const imgGate = Promise.withResolvers<void>()
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64')
  await page.route('**/api/img*', async route => {
    await imgGate.promise
    await route.fulfill({ status: 200, contentType: 'image/png', body: png })
  })
  await page.goto('/', { waitUntil: 'domcontentloaded' })
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  const card = page.locator('.card-lift').first()
  await expect(card).toBeVisible()
  await card.scrollIntoViewIfNeeded()
  await expect(card.locator('.skeleton-shimmer')).toBeVisible()
  expect(await card.getByText('测', { exact: true }).count()).toBe(0)
  const img = card.locator('img')
  await expect(img).toHaveAttribute('src', /poster\.jpg&v=pv1/)
  await expect(img).toHaveCSS('opacity', '0')
  imgGate.resolve()
  await expect(img).toHaveCSS('opacity', '1')
  expect(await img.evaluate((el: HTMLImageElement) => el.complete && el.naturalWidth > 0)).toBe(true)
  await expect(card.locator('.skeleton-shimmer')).toHaveCount(0)
})

test('detail page shows layout-matched skeleton until work loads', async ({ page }) => {
  await mockApi(page)
  const workGate = Promise.withResolvers<void>()
  await page.route('**/api/work?*', async route => {
    await workGate.promise
    await route.fulfill({ json: { ok: true, work } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', { exact: true }).first().click()
  const skeleton = page.getByRole('status', { name: '正在加载作品详情' })
  await expect(skeleton).toBeVisible()
  expect(await skeleton.locator('.skeleton-shimmer').count()).toBeGreaterThan(8)
  await expect(skeleton).toContainText('正在加载作品详情')
  workGate.resolve()
  await expect(page.getByRole('heading', { name: '测试作品', exact: true })).toBeVisible()
  await expect(skeleton).toHaveCount(0)
})

test('image cache header uses summary and shows only the latest 30 entries', async ({ page }) => {
  await mockApi(page)
  const all = Array.from({ length: 205 }, (_, i) => ({
    path: '动漫/作品/item-' + String(i).padStart(3, '0') + '.webp',
    relative_path: '动漫/作品/item-' + String(i).padStart(3, '0') + '.webp',
    size: 1024 + i, mtime: 1700000100 - i, atime: i % 2 ? 1700000200 : null,
  }))
  let listCalls = 0
  const listOffsets: number[] = []
  const listLimits: number[] = []
  let gate = Promise.resolve()
  const armGate = () => {
    const d = Promise.withResolvers<void>()
    gate = d.promise
    return () => d.resolve()
  }
  await page.route('**/api/image-cache/summary', route => route.fulfill({ json: {
    ok: true, exists: true, count: all.length, total_bytes: 1572864, generated_at: 1700000000,
  } }))
  await page.route('**/api/image-cache/list*', async route => {
    const url = new URL(route.request().url())
    const offset = Number(url.searchParams.get('offset') || '0')
    const limit = Number(url.searchParams.get('limit') || '100')
    listOffsets.push(offset)
    listLimits.push(limit)
    listCalls++
    await gate
    const pageItems = all.slice(offset, offset + limit)
    await route.fulfill({ json: {
      ok: true, exists: true, total: all.length, count: all.length, total_bytes: 1572864,
      offset, limit, has_more: offset + pageItems.length < all.length,
      items: pageItems, generated_at: 1700000001,
    } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await expect(page.getByText('205 条 · 1.5 MB')).toBeVisible()
  await expect.poll(() => listCalls).toBe(0)
  const cacheBtn = page.getByRole('button', { name: /缓存记录/ })
  await expect(cacheBtn).toHaveAttribute('aria-expanded', 'false')
  await expect(page.getByText('仅统计实际下载的图片；打开或读取不会更新下载时间，按缓存保留天数清理。')).toBeVisible()
  const releasePage0 = armGate()
  await cacheBtn.click()
  await expect(cacheBtn).toHaveAttribute('aria-expanded', 'true')
  await expect(page.locator('[aria-busy="true"]')).toContainText('加载中…')
  expect(listCalls).toBe(1)
  releasePage0()
  await expect(page.getByText('动漫/作品/item-000.webp')).toBeVisible()
  await expect(page.getByText('动漫/作品/item-029.webp')).toBeVisible()
  await expect(page.getByText('动漫/作品/item-030.webp')).toHaveCount(0)
  await expect(page.getByText('仅显示最近 30 条（共 205 条）')).toBeVisible()
  await expect(page.getByRole('button', { name: '下一页' })).toHaveCount(0)
  expect(listOffsets).toEqual([0])
  expect(listLimits).toEqual([30])
  await cacheBtn.click()
  await page.getByRole('radio', { name: '存储', exact: true }).click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await expect(page.getByText('205 条 · 1.5 MB')).toBeVisible()
  await cacheBtn.click()
  await expect(page.getByText('动漫/作品/item-000.webp')).toBeVisible()
  expect(listOffsets).toEqual([0, 0])
  expect(listLimits).toEqual([30, 30])
})

test('downloads page refreshes all panels from SSE change events', async ({ page }) => {
  await mockApi(page)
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
      emit(type: string) {
        ;(this.listeners[type] || []).forEach((fn) => fn({}))
      }
      close() {}
    }
    const w = window as unknown as { EventSource: typeof FakeEventSource }
    w.EventSource = FakeEventSource
  })
  let downloadsData: any = { ok: true, tasks: [], history: [] }
  let metaData: any = { ok: true, current: null, history: [], labels: {} }
  let cacheItems = [{ path: '动漫/作品/old.webp', relative_path: '动漫/作品/old.webp', size: 1024, mtime: 1700000100 }]
  let cacheSummary = { ok: true, exists: true, count: 1, total_bytes: 1024, generated_at: 1700000000 }
  await page.route('**/api/downloads', route => route.fulfill({ json: downloadsData }))
  await page.route('**/api/meta/job', route => route.fulfill({ json: metaData }))
  await page.route('**/api/image-cache/summary', route => route.fulfill({ json: cacheSummary }))
  await page.route('**/api/image-cache/list*', route => {
    const url = new URL(route.request().url())
    const limit = Number(url.searchParams.get('limit') || '100')
    const items = cacheItems.slice(0, limit)
    return route.fulfill({ json: {
      ok: true, exists: true, count: cacheItems.length, total: cacheItems.length,
      total_bytes: cacheSummary.total_bytes, offset: 0, limit,
      has_more: items.length < cacheItems.length, items, generated_at: 1700000001,
    } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await expect(page.getByText('任务 0 个 · 历史 0 条')).toBeVisible()
  await page.getByRole('button', { name: /缓存记录/ }).click()
  await expect(page.getByText('动漫/作品/old.webp')).toBeVisible()
  await page.waitForFunction(() => {
    const w = window as unknown as { __anifinEventSource?: unknown }
    return !!w.__anifinEventSource
  })
  downloadsData = {
    ok: true,
    tasks: [{ work: 'demo1', season: 1, ep: 1, title: '测试作品', progress: 42,
      progress_text: '115 离线下载 42%', added: 1700000200 }],
    history: [{ work: 'demo1', work_name: '测试作品', season: 1, ep: 1, title: '测试作品',
      status: 'queued', progress: 42, at: 1700000200 }],
  }
  metaData = {
    ok: true,
    current: { id: 1, kind: 'work_refresh', title: '元数据任务甲', running: true, total: 2, done: 1 },
    history: [
      { id: 2, kind: 'work_refresh', title: '历史任务乙', running: false,
        started: 1700000000, ended: 1700000010 },
      { id: 3, kind: 'meta_git', title: 'abc123def456', running: false, done: 0,
        total_works: 2, source: 'GitHub 官方', started: 1700000000, ended: 1700000010 },
    ],
    labels: { meta_git: 'git 元数据更新' },
  }
  cacheItems = [
    { path: '动漫/作品/new.webp', relative_path: '动漫/作品/new.webp', size: 1024, mtime: 1700000200 },
    cacheItems[0],
  ]
  cacheSummary = { ok: true, exists: true, count: 2, total_bytes: 2048, generated_at: 1700000020 }
  await page.evaluate(() => {
    const w = window as unknown as { __anifinEventSource: { emit: (type: string) => void } }
    w.__anifinEventSource.emit('change')
  })
  await expect(page.getByText('任务 1 个 · 历史 1 条')).toBeVisible()
  await expect(page.getByText(/元数据任务甲 · 运行中 1\/2/)).toBeVisible()
  await expect(page.getByText('历史任务 · 2')).toBeVisible()
  await page.getByRole('button', { name: /历史任务 · 2/ }).click()
  await expect(page.getByText('git 元数据更新 abc123def456 · 来源：GitHub 官方')).toBeVisible()
  await expect(page.getByText('2 部', { exact: true })).toBeVisible()
  await expect(page.getByText('0 条', { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: /测试作品 第一季/ }).last().click()
  await expect(page.getByText('115 离线下载 42%')).toBeVisible()
  await expect(page.getByText('2 条 · 2 KB')).toBeVisible()
  await expect(page.getByText('动漫/作品/new.webp')).toBeVisible()
})

test('failed download retry button only appears on the downloads page', async ({ page }) => {
  await mockApi(page)
  const retried: any[] = []
  await page.route('**/api/downloads', route => route.fulfill({ json: { ok: true,
    tasks: [{ status: 'failed', error: '超时', work: 'demo1', ep: 1, season: 1, title: '失败任务' }],
    history: [
      { status: 'failed', error: '下载失败', work: 'demo1', work_name: '测试作品', season: 1, ep: 2, at: 1700000100 },
    ],
  } }))
  await page.route('**/api/work/download_episode', route => {
    retried.push(route.request().postDataJSON())
    return route.fulfill({ json: { ok: true, refreshing: true,
      message: '已触发来源刷新，正在刷新' } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', { exact: true }).first().click()
  await expect(page.getByRole('heading', { name: '测试作品' })).toBeVisible()
  await expect(page.getByRole('button', { name: /重试失败项/ })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '重试', exact: true })).toHaveCount(0)
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await page.getByRole('button', { name: /测试作品 第一季/ }).click()
  const retry = page.locator('div.flex.items-start', { hasText: '失败任务' }).getByRole('button', { name: '重试', exact: true })
  await expect(retry).toBeVisible()
  await retry.click()
  await expect.poll(() => retried.length).toBe(1)
  expect(retried[0]).toMatchObject({ id: 'demo1', season: 1, ep: 1, retry: true })
})

test('download history group retry retries all failed items in that group only', async ({ page }) => {
  await mockApi(page)
  const retried: Record<string, unknown>[] = []
  await page.route('**/api/downloads', route => route.fulfill({ json: { ok: true, tasks: [],
    history: [
      { status: 'failed', error: '下载失败', work: 'demo1', work_name: '测试作品', season: 1, ep: 1, at: 1700000300 },
      { status: 'failed', error: '下载失败', work: 'demo1', work_name: '测试作品', season: 1, ep: 2, at: 1700000200 },
      { status: 'done', work: 'demo1', work_name: '测试作品', season: 1, ep: 3, at: 1700000100 },
      { status: 'done', work: 'demo1', work_name: '测试作品', season: 2, ep: 1, at: 1700000050 },
    ],
  } }))
  await page.route('**/api/work/download_episode', route => {
    const body: unknown = route.request().postDataJSON()
    if (body && typeof body === 'object') retried.push(body as Record<string, unknown>)
    return route.fulfill({ json: { ok: true, refreshing: true,
      message: '已触发来源刷新，正在刷新' } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  const failedGroup = page.locator('div.border-b', { has: page.getByRole('button', { name: /测试作品 第1季|测试作品 第一季/ }) })
  const okGroup = page.locator('div.border-b', { has: page.getByRole('button', { name: /测试作品 第2季|测试作品 第二季/ }) })
  await expect(failedGroup.getByRole('button', { name: '重试', exact: true })).toBeVisible()
  await expect(okGroup.getByRole('button', { name: '重试', exact: true })).toHaveCount(0)
  await failedGroup.getByRole('button', { name: '重试', exact: true }).click()
  await expect.poll(() => retried.length).toBe(2)
  expect(retried).toEqual(expect.arrayContaining([
    { id: 'demo1', season: 1, ep: 1, retry: true },
    { id: 'demo1', season: 1, ep: 2, retry: true },
  ]))
  expect(retried.some((x) => Number(x.ep) === 3 || Number(x.season) === 2)).toBeFalsy()
  await expect(page.getByText(/已触发来源刷新，正在刷新/)).toBeVisible()
})

test('transient download retry status replaces old failure without retry button', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/downloads', route => route.fulfill({ json: { ok: true,
    tasks: [{ work: 'demo1', season: 1, ep: 1, title: '测试作品', status: 'queued',
      progress_text: '115 并发已满，等待自动重试（第 2 次）', added: 1700000200 }],
    history: [
      { work: 'demo1', work_name: '测试作品', season: 1, ep: 1, title: '测试作品',
        status: 'failed', error: '旧失败', at: 1700000100 },
    ],
  } }))
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByRole('radio', { name: '下载', exact: true }).click()
  await page.getByRole('button', { name: /测试作品 第一季/ }).click()
  await expect(page.getByText('115 并发已满，等待自动重试（第 2 次）')).toBeVisible()
  await expect(page.getByText('旧失败')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '重试', exact: true })).toHaveCount(0)
})

test('detail source panel refreshes in background and updates without reload', async ({ page }) => {
  await mockApi(page)
  let refreshPosts = 0
  let workGets = 0
  let navigations = 0
  page.on('framenavigated', frame => { if (frame === page.mainFrame()) navigations += 1 })
  const withSources = (group: string) => ({
    ...work,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集', sources: [
      { source: 'dmhy', release_title: `[${group}] 测试作品 - 01 [1080p]`,
        quality: { group, resolution: '1080p' }, episode: 1 },
    ] }] }],
  })
  await page.route('**/api/work?*', async route => {
    workGets += 1
    await route.fulfill({ json: { ok: true, work: withSources(workGets > 1 ? '新组' : '旧组') } })
  })
  await page.route('**/api/work/sources/refresh', async route => {
    refreshPosts += 1
    await route.fulfill({ json: { ok: true, task_id: 't1', task: {
      task_id: 't1', work_id: 'demo1', status: 'running', running: true,
      total: 2, done: 0, current: '哔哩哔哩', errors: [], updated: 0,
    } } })
  })
  await page.route('**/api/work/sources/task?*', async route => {
    await route.fulfill({ json: { ok: true, task: {
      task_id: 't1', work_id: 'demo1', status: 'done', running: false,
      total: 2, done: 2, current: 'Nyaa.si', errors: [], updated: 4,
    } } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', { exact: true }).first().click()
  await expect(page.getByRole('heading', { name: '测试作品' })).toBeVisible()
  await page.locator('button[aria-expanded]', { hasText: '视频来源' }).click()
  await expect.poll(() => refreshPosts).toBeGreaterThan(0)
  await expect(page.getByRole('status').filter({ hasText: /正在刷新来源|已更新 \d+ 条/ })).toContainText(/正在刷新来源 \d+\/\d+|已更新 \d+ 条/)
  await expect(page.getByText(/已更新 4 条/)).toBeVisible({ timeout: 15000 })
  await expect(page.getByText('新组').first()).toBeVisible()
  expect(navigations).toBe(1)
  expect(workGets).toBeGreaterThan(1)
})

test('follow dialog shows local sources immediately with refresh progress', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/channels?*', route => route.fulfill({ json: { ok: true, channels: [
    { id: 'mikan_cn', name: '蜜柑计划（国内）', available: true, recommended: true, groups: [{ name: '本地组', count: 3, score: 90 }] },
  ] } }))
  await page.route('**/api/work?id=*', route => route.fulfill({ json: { ok: true, work: {
    ...work,
    seasons: [{ season: 1, episodes: [{ ep: 1, name: '第一集', file: 'TestGroup - S01E01.strm', groups: ['本地组'] }] }],
  } } }))
  await page.route('**/api/work/sources/refresh', route => route.fulfill({ json: {
    ok: true, task_id: 't2', task: {
      task_id: 't2', work_id: 'demo1', status: 'running', running: true,
      total: 3, done: 1, current: '动漫花园 DMHY', errors: [], updated: 0,
    },
  } }))
  let polls = 0
  await page.route('**/api/work/sources/task?*', route => {
    polls += 1
    return route.fulfill({ json: { ok: true, task: polls === 1 ? {
      task_id: 't2', work_id: 'demo1', status: 'running', running: true,
      total: 3, done: 1, current: '动漫花园 DMHY', errors: [], updated: 0,
    } : {
      task_id: 't2', work_id: 'demo1', status: 'done', running: false,
      total: 3, done: 3, current: 'Nyaa.si', errors: [], updated: 7,
    } } })
  })
  await page.goto('/')
  const skip = page.getByRole('button', { name: '跳过指南' })
  if (await skip.isVisible()) await skip.click()
  await page.getByText('测试作品', { exact: true }).first().click()
  await page.getByRole('button', { name: '开始追番', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('button', { name: /本地组.*本地已有 1 集/ })).toBeVisible()
  await expect(dialog.getByRole('status').filter({ hasText: /正在刷新来源|已更新 \d+ 条/ })).toContainText(/正在刷新来源 \d+\/\d+|已更新 \d+ 条/)
  await expect(dialog.getByText(/已更新 7 条/)).toBeVisible({ timeout: 15000 })
})
