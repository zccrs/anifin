import { CommunitySettings, ContributionDialog, CorrectionTarget, ReportIssueDialog } from './Community'
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Onboarding, hasSeenOnboarding } from './Onboarding'
import { createPortal } from 'react-dom'
import { GlassTabs, GlassCard, GlassSlideToConfirm } from './components/liquid-glass'
import {
  GlassDialog, GlassDialogContent, GlassDialogTitle, GlassDialogDescription, GlassDialogFooter, GlassDialogClose,
} from './components/liquid-glass/glass-dialog'
import {
  GlassDropdownMenu, GlassDropdownMenuTrigger, GlassDropdownMenuContent, GlassDropdownMenuItem,
} from './components/liquid-glass/glass-dropdown-menu'
import { GlassToaster, toast } from './components/liquid-glass/glass-toast'
import { sweepPage } from './components/liquid-glass/glass-sweep'
import { Checkbox } from './components/liquid-glass/controls/Checkbox'
import { Switch } from './components/liquid-glass/controls/Switch'
import { pinyin } from 'pinyin-pro'
import { fmtSize } from './formatSize'

type Any = any

const normSearch = (s: Any): string => String(s ?? '').normalize('NFKC').toLowerCase()
  .replace(/[\s\u3000·・\-—_：:，,。.!！?？/\\'"“”‘’()（）\[\]【】]+/g, '')

const editDistance = (a: string, b: string): number => {
  const m = a.length, n = b.length
  if (!m) return n
  if (!n) return m
  let prev = Array.from({ length: n + 1 }, (_, j) => j)
  for (let i = 1; i <= m; i++) {
    const cur = [i]
    let rowMin = i
    for (let j = 1; j <= n; j++) {
      const v = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1))
      cur.push(v)
      if (v < rowMin) rowMin = v
    }
    if (rowMin > 3) return rowMin
    prev = cur
  }
  return prev[n]
}

const approxIncludes = (hay: string, q: string): boolean => {
  if (!hay || !q) return false
  if (hay.includes(q)) return true
  if (q.length < 2) return false
  const maxDist = q.length >= 6 ? 2 : 1
  for (let L = Math.max(1, q.length - maxDist); L <= q.length + maxDist; L++) {
    if (L > hay.length) continue
    for (let i = 0; i <= hay.length - L; i++) {
      if (editDistance(q, hay.slice(i, i + L)) <= maxDist) return true
    }
  }
  return false
}

const pinyinFull = (s: string): string => normSearch(pinyin(s, { toneType: 'none', type: 'array' }).join(''))
const pinyinInitials = (s: string): string => normSearch(pinyin(s, { pattern: 'first', toneType: 'none', type: 'array' }).join(''))

const textMatchScore = (text: Any, q: string): number => {
  const h = normSearch(text)
  if (!h) return 0
  if (h === q) return 1000
  if (h.startsWith(q)) return 800
  if (h.includes(q)) return 650
  if (approxIncludes(h, q)) return 480
  try {
    if (pinyinFull(text).includes(q)) return 700
    if (pinyinInitials(text).includes(q)) return 600
  } catch (e) {}
  return 0
}

function showBanner(text: string) {
  try { window.dispatchEvent(new CustomEvent('anifin-banner', { detail: { text } })) } catch (e) {}
}

function notificationTime(ts: unknown) {
  const date = new Date(Number(ts) * 1000)
  if (!Number.isFinite(date.getTime())) return ''
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

const SETTINGS_INDEX = [
  { id: 'set-basic', label: '基础设置', keys: '对外访问地址 public_base 本地目录 过滤规则 最低评分 儿童剧 R18' },
  { id: 'set-timing', label: '超时与计划任务', keys: '超时 时间 定时 计划任务 追番间隔 轮询 时区 重试 追番历史 阈值 集数' },
  { id: 'set-jellyfin', label: '内置媒体服务', keys: '媒体用户 测试连接 复制服务地址 用户列表 新建用户 复制用户名 复制密码 弹幕 danmu_api 实时弹幕 平台限制 Jellyfin' },
  { id: 'set-mounts', label: '存储与下载（挂载）', keys: '挂载 懒猫网盘 视频目录 视频存储目录 懒猫下载器 115 夸克 网盘 挂载向导 扫码登录 添加挂载' },
  { id: 'set-notify', label: '通知渠道', keys: '通知 webhook bark telegram 渠道 发送测试 添加渠道' },
  { id: 'set-bili', label: '视频下载来源：哔哩哔哩', keys: '视频下载来源 哔哩哔哩 bilibili B站 扫码登录 大会员 镜像 站点 RSS 蜜柑 mikan nyaa' },
  { id: 'set-meta', label: '元数据同步', keys: '元数据 git 同步 分支 刷新间隔 镜像 GitHub' },
  { id: 'set-community', label: 'GitHub 社区', keys: 'GitHub 登录 授权 元数据 纠错 PR 贡献' },
  { id: 'set-assistant', label: '小龙猫联动', keys: '小龙猫 AI 助手 MCP 技能 选源 质检 连接 观看历史 观看时长 偏好 推荐' },
]

function scrollToSetting(id: string) {
  // 放到下一个宏任务，等搜索浮层卸载后再定位（不用 requestAnimationFrame：部分 WebView 后台会停 rAF）
  setTimeout(() => {
    const el = document.getElementById(id)
    if (!el) return
    const top = Math.max(0, el.getBoundingClientRect().top + window.scrollY - 90)
    const y0 = window.scrollY
    el.classList.add('search-flash')
    try { window.scrollTo({ top, behavior: 'smooth' }) } catch (e) { window.scrollTo(0, top) }
    setTimeout(() => el.classList.remove('search-flash'), 1600)
    // 有些 WebView/浏览器平滑滚动不生效：350ms 后仍在原地则直接跳转
    setTimeout(() => {
      if (Math.abs(window.scrollY - y0) < 3 && Math.abs(window.scrollY - top) > 10) window.scrollTo(0, top)
    }, 350)
  }, 30)
}

async function copyText(t: string, label: string) {
  if (!t) { showBanner('没有可复制的' + label); return false }
  try { await navigator.clipboard.writeText(t) }
  catch (e) {
    const ta = document.createElement('textarea'); ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0'
    document.body.appendChild(ta); ta.select()
    try { document.execCommand('copy') } catch (e2) {}
    ta.remove()
  }
  showBanner('已复制' + label)
  return true
}

async function api(path: string, opt?: Any): Promise<Any> {
  try {
    const r = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...(opt || {}) })
    return await r.json()
  } catch (e) { return { ok: false, error: String(e) } }
}
const post = (path: string, body: Any) => api(path, { method: 'POST', body: JSON.stringify(body || {}) })

const downloadedEpisodes = (work: Any, season?: number | null): Any[] => {
  const out: Any[] = []
  for (const s of (work && work.seasons) || []) {
    const sn = Number(s.season) || 1
    if (season != null && sn !== Number(season)) continue
    for (const e of s.episodes || s.eps || []) {
      if (e && typeof e === 'object' && !Array.isArray(e) && e.file && !e.placeholder) {
        out.push({ season: sn, ep: Number(e.ep) || 0, groups: Array.isArray(e.groups) ? e.groups.map(String) : [], file: String(e.file) })
      }
    }
  }
  return out
}

const localCountForGroup = (episodes: Any[], group: unknown): number => {
  const name = String(group || '').trim()
  if (!name) return 0
  return episodes.filter((e: Any) => (e.groups || []).some((g: string) => g.trim() === name)).length
}

const I = {
  search: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><circle cx="11" cy="11" r="6.5" /><path d="m16 16 4.5 4.5" /></svg>,
  bell: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" /><path d="M13.7 21a2 2 0 0 1-3.4 0" /></svg>,
  theme: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M20.5 14.5A8.5 8.5 0 1 1 9.5 3.5a6.6 6.6 0 0 0 11 11z" /></svg>,
  sort: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M8 20V4" /><path d="m5 7 3-3 3 3" /><path d="M16 4v16" /><path d="m13 17 3 3 3-3" /></svg>,
  refresh: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M21 12a9 9 0 1 1-2.6-6.4" /><path d="M21 3v6h-6" /></svg>,
  jf: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M11.1 4.1a1.05 1.05 0 0 1 1.8 0l7.6 13.6a1.05 1.05 0 0 1-.9 1.56H4.4a1.05 1.05 0 0 1-.9-1.56z" /><path d="M12 11.1 14.1 15h-4.2z" fill="currentColor" stroke="none" /></svg>,
  home: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M3 10.5 12 3l9 7.5" /><path d="M5.5 9.2V20h13V9.2" /></svg>,
  follow: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="m12 3.8 2.5 5.1 5.6.8-4.1 4 1 5.6-5-2.7-5 2.7 1-5.6-4.1-4 5.6-.8z" /></svg>,
  downloads: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M12 4v10.5" /><path d="m7.8 10.4 4.2 4.2 4.2-4.2" /><path d="M4.5 19.5h15" /></svg>,
  storage: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M3 7.5a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" /></svg>,
  settings: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" /></svg>,
  logs: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M4 6h16M4 12h16M4 18h10" /></svg>,
  help: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="9" /><path d="M9.5 9.3a2.5 2.5 0 1 1 3.6 2.2c-.7.4-1.1.9-1.1 1.7" /><circle cx="12" cy="17" r=".6" fill="currentColor" /></svg>,
  about: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="9" /><path d="M12 11v6" /><circle cx="12" cy="7.6" r=".6" fill="currentColor" /></svg>,
}

function pathQuarterOf(w: Any): string {
  const m = /(\d{4})年-(冬季番|春季番|夏季番|秋季番)/.exec(String((w && w.path) || ''))
  return m ? m[0] : ''
}
function quarterListOf(w: Any): string[] {
  const qs = Array.isArray(w && w.quarters) ? (w.quarters as Any[]).filter((x) => /^\d{4}年-(冬季番|春季番|夏季番|秋季番)$/.test(String(x || ''))) : []
  const pq = pathQuarterOf(w)
  if (pq) return [pq]
  if (qs.length) return qs.map(String)
  return []
}
function quarterOf(w: Any): string {
  // 卡片/列表显示本季度，优先取作品所在目录的季度，避免长期连载作品落到早年的分集播出季度
  return pathQuarterOf(w) || quarterListOf(w)[0] || ''
}
function inQuarter(w: Any, q: string): boolean {
  return quarterListOf(w).includes(q)
}
function quarterForDate(d: Date = new Date()): string {
  const y = d.getFullYear(), m = d.getMonth() + 1
  const season = m <= 3 ? '冬季番' : m <= 6 ? '春季番' : m <= 9 ? '夏季番' : '秋季番'
  return `${y}年-${season}`
}
const SEASON_MONTH_LABEL: Record<string, string> = { 冬季番: '一月', 春季番: '四月', 夏季番: '七月', 秋季番: '十月' }
function shortQuarter(q: string): string {
  const m = /^(\d{4})年-(冬季番|春季番|夏季番|秋季番)$/.exec(String(q || ''))
  if (m) return m[1].slice(2) + '年' + (SEASON_MONTH_LABEL[m[2]] || m[2])
  return String(q || '').replace('年-', '年 ')
}
function quarterLabel(q: string): string {
  const m = /^(\d{4})年-(冬季番|春季番|夏季番|秋季番)$/.exec(String(q || ''))
  if (m) return m[1] + '年' + (SEASON_MONTH_LABEL[m[2]] || m[2])
  return String(q || '').replace('年-', '年 ')
}
function seasonForQuarter(w: Any, q: string | null): number | null {
  if (!w || !q) return null
  const m = w.season_by_quarter
  if (m && m[q] != null) return Number(m[q])
  const meta = Array.isArray(w.season_meta) ? w.season_meta : []
  if (meta.length === 1) return Number(meta[0].season)
  return null
}
function seasonMetaOf(w: Any, sn: number | null): Any | null {
  if (!w || sn == null || !Array.isArray(w.season_meta)) return null
  return w.season_meta.find((x: Any) => Number(x.season) === Number(sn)) || null
}
const followHistoryThreshold = (cfg: Any): number => {
  const raw = cfg && cfg.engine ? cfg.engine.follow_history_threshold : 30
  const n = Number(raw)
  return Number.isFinite(n) && n >= 1 ? Math.floor(n) : 30
}
const compareRank = (a: Any[], b: Any[]): number => {
  const n = Math.max(a.length, b.length)
  for (let i = 0; i < n; i += 1) {
    const x = a[i] == null ? 0 : a[i]
    const y = b[i] == null ? 0 : b[i]
    if (x < y) return -1
    if (x > y) return 1
  }
  return 0
}
const groupRank = (g: Any, c: Any): Any[] => {
  const tgt = Number((g && (g.target_eps ?? g.expected_eps)) ?? (c && (c.target_eps ?? c.expected_eps)) ?? 0)
  const cnt = Number((g && g.count) || 0)
  const complete = (g && typeof g.complete === 'boolean')
    ? g.complete
    : (tgt > 0 ? cnt >= tgt : cnt > 0)
  const ratio = tgt > 0 ? cnt / tgt : 1
  const score = Number((g && g.score) || 0)
  return [complete ? 0 : 1, -Math.round(ratio * 10000) / 10000, -score, -cnt, String((g && g.name) || '')]
}
const bestChannelGroup = (c: Any): Any | null => {
  const gs = Array.isArray(c && c.groups) ? c.groups.filter((g: Any) => g && typeof g === 'object') : []
  if (!gs.length) return null
  return [...gs].sort((a: Any, b: Any) =>
    compareRank(groupRank(a, c), groupRank(b, c)) ||
    (Number(!!b.recommended) - Number(!!a.recommended)) ||
    String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN')
  )[0]
}
const channelGroupKey = (g: Any): string => String(
  (g && g.selection_key) || (g && g.name) || '',
)
const channelGroupName = (g: Any): string => String(
  (g && (g.group || g.name)) || '',
)
const channelRank = (c: Any): Any[] => {
  const g = bestChannelGroup(c)
  if (g) return [0, ...groupRank(g, c)]
  const raw = c && c.score
  const n = raw == null ? NaN : Number(raw)
  const sc = Number.isFinite(n) ? Math.floor(n) : -999
  return [1, sc >= 0 ? 0 : 1, 0, -sc, 0, '']
}
const bestFollowChannel = (options: Any[], availableOnly = true): Any | null => {
  const list = (options || []).filter((c: Any) => c && (!availableOnly || c.available))
  if (!list.length) return null
  return [...list].sort((a: Any, b: Any) =>
    compareRank(channelRank(a), channelRank(b)) ||
    (Number(!!b.recommended) - Number(!!a.recommended)) ||
    String(a.id || '').localeCompare(String(b.id || ''))
  )[0]
}
function qkey(q: string): number {
  const m = /(\d{4})年-(冬季番|春季番|夏季番|秋季番)/.exec(q || '')
  if (!m) return 0
  const sm: Any = { 冬季番: 1, 春季番: 4, 夏季番: 7, 秋季番: 10 }
  return parseInt(m[1], 10) * 100 + (sm[m[2]] || 0)
}
function imgUrl(rel: Any, version?: Any): string {
  const v = version ? ('&v=' + encodeURIComponent(String(version))) : ''
  return '/api/img?path=' + encodeURIComponent(String(rel || '')) + v
}
function posterUrl(w: Any): string {
  const v = w.poster_v ? ('&v=' + encodeURIComponent(w.poster_v)) : ''
  if (w.poster_cache) return '/api/poster?id=' + encodeURIComponent(w.id) + v
  if (!w.path) return ''
  return imgUrl(w.path + '/' + (w.poster || 'poster.jpg'), w.poster_v)
}

const PosterArt = ({ w, title, imgClass = 'size-full object-cover', style, fallbackClass, loading = 'lazy', draggable }: Any) => {
  const url = posterUrl(w)
  const [loadedUrl, setLoadedUrl] = useState('')
  const [failedUrl, setFailedUrl] = useState('')
  const hasPoster = !!(w && (w.has_poster || w.poster) && url)
  if (!hasPoster || failedUrl === url) {
    return (
      <div className={'flex size-full items-center justify-center font-bold ' + (fallbackClass || 'text-lg text-[color:var(--text-3)]')}>
        {(String(title || (w && w.title) || '?')).slice(0, 1)}
      </div>
    )
  }
  const loaded = loadedUrl === url
  return (
    <>
      {!loaded && <div className="skeleton-shimmer absolute inset-0" aria-hidden="true" />}
      <img src={url} loading={loading} alt="" draggable={draggable}
        className={imgClass + ' transition-opacity duration-200 ' + (loaded ? 'opacity-100' : 'opacity-0')}
        style={style} onLoad={() => setLoadedUrl(url)} onError={() => setFailedUrl(url)} />
    </>
  )
}

const DetailLoadingSkeleton = () => (
  <div role="status" aria-busy="true" aria-label="正在加载作品详情" className="flex flex-col gap-3">
    <span className="sr-only">正在加载作品详情…</span>
    <div className="relative left-1/2 -mt-[calc(68px+env(safe-area-inset-top,0px))] mb-4 h-[calc(var(--heroH)+env(safe-area-inset-top,0px))] w-screen -translate-x-1/2 overflow-hidden [--heroH:min(46vh,400px)] md:mb-6 md:[--heroH:520px]">
      <div className="skeleton-shimmer absolute inset-0" aria-hidden="true" />
      <div className="absolute inset-0" style={{ background: 'linear-gradient(180deg, rgba(0,0,0,0) 28%, rgba(0,0,0,.16) 58%, rgba(0,0,0,.34) 100%)' }} />
      <div className="absolute inset-x-0 bottom-[56px] flex flex-col items-center gap-1.5 px-4 text-center">
        <div className="skeleton-shimmer h-10 w-28 rounded-full" aria-hidden="true" />
        <div className="skeleton-shimmer h-8 w-52 max-w-[70vw] rounded-full" aria-hidden="true" />
        <div className="flex flex-wrap items-center justify-center gap-2" aria-hidden="true">
          <div className="skeleton-shimmer h-3 w-10 rounded-full" />
          <div className="skeleton-shimmer h-3 w-8 rounded-full" />
          <div className="skeleton-shimmer h-3 w-14 rounded-full" />
        </div>
      </div>
    </div>
    <div className="flex flex-col gap-3">
      <Panel className="p-4">
        <div className="skeleton-shimmer h-4 w-20 rounded-full" aria-hidden="true" />
        <div className="mt-3 space-y-2" aria-hidden="true">
          <div className="skeleton-shimmer h-3 w-full rounded-full" />
          <div className="skeleton-shimmer h-3 w-[91%] rounded-full" />
          <div className="skeleton-shimmer h-3 w-[76%] rounded-full" />
        </div>
      </Panel>
      <Panel className="p-4">
        <div className="skeleton-shimmer h-4 w-24 rounded-full" aria-hidden="true" />
        <div className="mt-3 flex flex-col gap-2" aria-hidden="true">
          {Array.from({ length: 4 }).map((_, i) => (
            <div key={i} className="flex items-center gap-3">
              <div className="skeleton-shimmer size-9 shrink-0 rounded-full" />
              <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                <div className="skeleton-shimmer h-3 w-1/3 rounded-full" />
                <div className="skeleton-shimmer h-2.5 w-1/2 rounded-full" />
              </div>
            </div>
          ))}
        </div>
      </Panel>
    </div>
  </div>
)

const HomeLoadingSkeleton = () => (
  <div role="status" aria-busy="true" aria-label="正在加载番剧">
    <span className="sr-only">正在加载番剧…</span>
    <div className="relative left-1/2 mb-4 h-[calc(var(--heroH)+env(safe-area-inset-top,0px))] w-screen -translate-x-1/2 overflow-hidden [--heroH:min(46vh,400px)] md:mb-6 md:[--heroH:520px]">
      <div className="skeleton-shimmer absolute inset-0" />
      <div className="absolute inset-x-0 bottom-[56px] flex flex-col items-center gap-2 px-4">
        <div className="skeleton-shimmer h-7 w-52 max-w-[70vw] rounded-full" />
        <div className="skeleton-shimmer h-3 w-24 rounded-full" />
      </div>
    </div>
    <div className="flex flex-col gap-4" aria-hidden="true">
      <div className="flex items-center gap-2">
        <div className="skeleton-shimmer h-6 w-16 rounded-full" />
        <div className="skeleton-shimmer h-3 w-10 rounded-full" />
      </div>
      <div className="grid grid-cols-3 gap-2 md:grid-cols-[repeat(auto-fill,minmax(150px,1fr))] md:gap-3">
        {Array.from({ length: 12 }).map((_, i) => (
          <div key={i} className="overflow-hidden rounded-[18px] border border-[color:var(--hairline)] bg-white shadow-[0_1px_2px_rgba(0,0,0,.03),0_4px_14px_rgba(0,0,0,.04)] dark:bg-[#141927]">
            <div className="skeleton-shimmer aspect-[2/3] w-full" />
            <div className="px-2 py-2">
              <div className="skeleton-shimmer h-3.5 w-4/5 rounded-full" />
            </div>
          </div>
        ))}
      </div>
    </div>
  </div>
)

const Panel = ({ className = '', children, ...rest }: Any) => (
  <div
    className={
      'overflow-x-clip rounded-[22px] border border-[color:var(--hairline)] bg-white text-[#1d1d1f] shadow-[0_1px_2px_rgba(0,0,0,.03),0_4px_14px_rgba(0,0,0,.04)] dark:border-[color:var(--hairline)] dark:bg-[#141927] dark:text-[#e8ecf5] ' +
      className
    }
    {...rest}
  >
    {children}
  </div>
)

function MiddleEllipsis({ text, maxLines = 5, className = '' }: Any) {
  const value = String(text ?? '')
  const ref = useRef<Any>(null)
  const [shown, setShown] = useState(value)
  const widthRef = useRef(0)
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    const fit = () => {
      const width = el.clientWidth
      if (!width) return
      widthRef.current = width
      const lh = parseFloat(getComputedStyle(el).lineHeight) || 20
      const fits = (s: string) => {
        el.textContent = s
        return Math.round(el.scrollHeight / lh) <= maxLines
      }
      if (fits(value)) { el.textContent = value; setShown(value); return }
      let lo = 2, hi = Math.max(2, value.length - 1), best = '…'
      while (lo <= hi) {
        const mid = Math.floor((lo + hi) / 2)
        const headLen = Math.max(1, Math.floor(mid * 0.6))
        const tailLen = Math.max(1, mid - headLen)
        const cand = headLen + tailLen >= value.length
          ? value
          : value.slice(0, headLen) + '…' + value.slice(value.length - tailLen)
        if (fits(cand)) { best = cand; lo = mid + 1 } else hi = mid - 1
      }
      el.textContent = best
      setShown(best)
    }
    fit()
    let ro: Any = null
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => {
        const w = el.clientWidth
        if (w && w !== widthRef.current) fit()
      })
      ro.observe(el)
    }
    return () => { if (ro) ro.disconnect() }
  }, [value, maxLines])
  return <span ref={ref} className={'block min-w-0 whitespace-normal break-words leading-5 [overflow-wrap:anywhere] ' + className}>{shown}</span>
}

function TreeNode({ mid, name, path, tag, autoPath, onAutoPathDone }: Any) {
  const [open, setOpen] = useState(false)
  const [items, setItems] = useState<Any[] | null>(null)
  const [err, setErr] = useState('')
  const ref = useRef<Any>(null)
  const autoKey = Array.isArray(autoPath) ? autoPath.join('/') : null
  const loadItems = async () => {
    if (items !== null) return
    const d = await api('/api/mount/tree?id=' + encodeURIComponent(mid) + '&path=' + encodeURIComponent(path || ''))
    if (!d.ok) { setErr(d.error || '加载失败'); setItems([]); return }
    setItems(d.items || [])
  }
  const toggle = async () => {
    if (open) { setOpen(false); return }
    setOpen(true)
    await loadItems()
  }
  useEffect(() => {
    if (autoKey === null) return
    setOpen(true)
    void loadItems()
  }, [autoKey, mid, path])
  useEffect(() => {
    if (autoKey === null || items === null || !Array.isArray(autoPath)) return
    if (autoPath.length === 0) {
      try { ref.current && ref.current.scrollIntoView({ block: 'center', behavior: 'smooth' }) } catch (e) {}
      try { onAutoPathDone && onAutoPathDone() } catch (e) {}
      return
    }
    const hasMatch = items.some((it: Any) => it.dir !== false && String(it.name || '') === String(autoPath[0]))
    if (!hasMatch) { try { onAutoPathDone && onAutoPathDone() } catch (e) {} }
  }, [autoKey, items])
  return (
    <div ref={ref} className="text-sm">
      <div className="flex items-center">
      <button className="flex min-w-0 flex-1 items-center gap-2 rounded-xl px-2 py-2 text-left active:bg-current/5" onClick={toggle}>
        <svg viewBox="0 0 24 24" className={'size-3.5 shrink-0 transition-transform ' + (open ? 'rotate-90' : '')} fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="m9 6 6 6-6 6" /></svg>
        <MiddleEllipsis text={name} className="flex-1 text-left" />
        {tag ? <span className="ml-auto rounded-full bg-current/10 px-2 py-0.5 text-[10px] text-[color:var(--text-3)]">{tag}</span> : null}
      </button>
      </div>
      {open && (
        <div className="ml-4 border-l border-current/10 pl-2">
          {items === null && <div className="py-1 text-xs text-[color:var(--text-3)]">加载中…</div>}
          {err && <div className="py-1 text-xs text-red-500">{err}</div>}
          {items !== null && items.length === 0 && !err && <div className="py-1 text-xs text-[color:var(--text-3)]">（空目录）</div>}
          {(items || []).map((it: Any) => {
            if (it.dir === false) {
              return (
                <div key={it.id || it.name} className="flex items-center gap-2 rounded-xl px-2 py-2 text-sm text-[color:var(--text-3)]">
                  <span className="size-3.5 shrink-0" />
                  <MiddleEllipsis text={it.name} className="flex-1 text-[color:var(--text-3)]" />
                  {it.size ? <span className="shrink-0 text-[10px] tabular-nums">{fmtSize(it.size)}</span> : null}
                </div>
              )
            }
            const match = autoKey !== null && Array.isArray(autoPath) && autoPath.length > 0 && String(it.name || '') === String(autoPath[0])
            return (
              <TreeNode key={it.id || it.name} mid={mid} name={it.name || it.id} path={it.id}
                autoPath={match ? autoPath.slice(1) : undefined}
                onAutoPathDone={match ? onAutoPathDone : undefined} />
            )
          })}
        </div>
      )}
    </div>
  )
}

function MetaStoragePanel({ onOpen }: Any) {
  const [layers, setLayers] = useState<Any[]>([])
  const [err, setErr] = useState('')
  const [open, setOpen] = useState(false)
  const isMobile = typeof window !== 'undefined' && (window.matchMedia('(max-width: 640px)').matches || /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || ''))
  useEffect(() => {
    api('/api/meta/storage/layers').then((d) => {
      if (d && d.ok) setLayers(d.layers || [])
      else setErr((d && d.error) || '加载失败')
    }).catch((e: Any) => setErr(String(e || '加载失败')))
  }, [])
  const metaMounts = layers.map((l: Any) => ({ id: 'meta:' + l.id, name: l.label, type: '元数据', fixed: false }))
  return (
    <Panel className="mb-3 p-4">
      <div className="flex items-center justify-between gap-2">
        <button type="button" aria-expanded={open} onClick={() => setOpen((v) => !v)} className="min-w-0 flex-1 text-left">
          <div className="text-[15px] font-semibold tracking-[-0.01em]">元数据 <span className="ml-1 text-xs font-normal text-[color:var(--text-3)]">{open ? '▾' : '▸'}</span></div>
          <div className="mt-0.5 text-xs text-[color:var(--text-3)]">三层从上层到底层排列：用户可写 → 图片缓存（临时写入） → git 只读，越底层越在下面</div>
        </button>
        <Btn size="sm" material="tinted" className="!h-8 !px-2.5 !text-xs" onClick={onOpen}>存储分析 ›</Btn>
      </div>
      {open && (
        <div className="mt-2">
          {err && <div className="py-1 text-xs text-red-500">{err}</div>}
          {!layers.length && !err && <div className="py-2 text-xs text-[color:var(--text-3)]">加载中…</div>}
          {isMobile ? (
            <MobileStorageBrowser bare mounts={metaMounts} target={null} title="" hint="选择元数据层进入" />
          ) : layers.map((l: Any) => (
            <div key={l.id} className="border-b border-current/10 py-1 last:border-b-0">
              <TreeNode mid={'meta:' + l.id} name={l.label} path="" />
              <div className="flex items-center justify-between gap-2 pl-7 pr-2 pb-1 text-[11px] text-[color:var(--text-3)]">
                <span className="min-w-0 truncate">{l.path}</span>
              </div>
            </div>
          ))}
        </div>
      )}
    </Panel>
  )
}

function MetaStorageAnalysis({ onBack }: Any) {
  const [data, setData] = useState<Any>(null)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const load = (force = false) => {
    setBusy(true)
    api('/api/meta/storage' + (force ? '?force=1' : '')).then((d) => {
      if (d && d.ok) { setData(d); setErr('') }
      else setErr((d && d.error) || '加载失败')
    }).catch((e: Any) => setErr(String(e || '加载失败'))).finally(() => setBusy(false))
  }
  useEffect(() => { load(true) }, [])
  const layers = data?.layers || []
  const colors = ['#0ea5e9', '#8b5cf6', '#f59e0b', '#22c55e', '#ec4899', '#64748b']
  return (
    <div>
      <div className="mb-3 flex items-center justify-between gap-2">
        <button type="button" className="rounded-xl border border-current/15 px-3 py-1.5 text-sm" onClick={onBack}>‹ 返回存储</button>
        <div className="text-[15px] font-semibold">元数据存储分析</div>
        <button type="button" disabled={busy} className="rounded-xl border border-current/15 px-3 py-1.5 text-xs disabled:opacity-40" onClick={() => load(true)}>{busy ? '统计中…' : '刷新'}</button>
      </div>
      <Panel className="p-4">
        <div className="mb-3 flex items-baseline justify-between gap-2">
          <div>
            <div className="text-xs text-[color:var(--text-3)]">元数据总占用</div>
            <div className="text-3xl font-bold tracking-tight tabular-nums">{fmtSize(data?.total_bytes) || '0 B'}</div>
          </div>
          <div className="text-right text-xs text-[color:var(--text-3)]">仅统计元数据<br />不含网盘与视频</div>
        </div>
        {err && <div className="mb-2 text-xs text-red-500">{err}</div>}
        <div className="mb-4 flex h-4 w-full overflow-hidden rounded-full bg-current/10">
          {layers.filter((l: Any) => l.bytes > 0).map((l: Any, i: number) => (
            <div key={l.id} title={l.label + ' ' + l.percent + '%'}
              style={{ width: Math.max(Number(l.percent) || 0, 0) + '%', background: colors[i % colors.length] }} />
          ))}
        </div>
        {!data && !err && <div className="py-3 text-xs text-[color:var(--text-3)]">统计中…</div>}
        {layers.map((l: Any, i: number) => (
          <div key={l.id} className="border-b border-current/10 py-3 last:border-b-0">
            <div className="flex items-center gap-2">
              <span className="size-2.5 shrink-0 rounded-full" style={{ background: colors[i % colors.length] }} />
              <span className="min-w-0 flex-1 truncate text-sm font-medium">{l.label}</span>
              <span className="shrink-0 text-sm font-semibold tabular-nums">{fmtSize(l.bytes) || '0 B'}</span>
              <span className="w-14 shrink-0 text-right text-xs tabular-nums text-[color:var(--text-3)]">{l.percent || 0}%</span>
            </div>
            <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-current/10">
              <div className="h-full rounded-full" style={{ width: Math.max(Number(l.percent) || 0, 0) + '%', background: colors[i % colors.length] }} />
            </div>
            <div className="mt-1.5 flex items-start justify-between gap-2 text-[11px] text-[color:var(--text-3)]">
              <span className="min-w-0 break-all">{l.path}</span>
              <span className="shrink-0">{Number(l.files || 0).toLocaleString()} 个文件</span>
            </div>
            {l.description ? <div className="mt-1 text-[11px] leading-4 text-[color:var(--text-3)]">{l.description}</div> : null}
          </div>
        ))}
        {data?.note ? <div className="mt-3 text-[11px] text-[color:var(--text-3)]">{data.note}</div> : null}
      </Panel>
    </div>
  )
}

function MobileStorageBrowser({mounts, target, bare = false, title = '存储目录', hint = '选择一个存储挂载进入', onTargetConsumed}: Any) {
  const [stack, setStack] = useState<Any[]>([])
  const [items, setItems] = useState<Any[] | null>(null)
  const [err, setErr] = useState('')
  const [loading, setLoading] = useState(false)
  const load = async (mid: string, path: string) => {
    setLoading(true); setErr('')
    const d = await api('/api/mount/tree?id=' + encodeURIComponent(mid) + '&path=' + encodeURIComponent(path || ''))
    setLoading(false)
    if (!d.ok) { setItems([]); setErr(d.error || '加载失败'); return }
    setItems(d.items || [])
  }
  useEffect(() => {
    let cancelled = false
    const init = async () => {
      if (!stack.length) { setItems(null); return }
      await load(stack[stack.length - 1].mid, stack[stack.length - 1].path || '')
    }
    void init()
    return () => { cancelled = true }
  }, [stack.length])
  useEffect(() => {
    let cancelled = false
    const consume = () => { if (!cancelled) { try { onTargetConsumed && onTargetConsumed() } catch (e) {} } }
    const walk = async () => {
      if (!target || !target.mid) return
      if (!Array.isArray(target.segments) || !target.segments.length) { consume(); return }
      let path = ''
      const st: Any[] = []
      for (const seg of target.segments) {
        const d = await api('/api/mount/tree?id=' + encodeURIComponent(target.mid) + '&path=' + encodeURIComponent(path))
        if (!d.ok) break
        const hit = (d.items || []).find((x: Any) => String(x.name) === String(seg) && x.dir !== false)
        if (!hit) break
        st.push({ mid: target.mid, name: hit.name, path: hit.id })
        path = hit.id
      }
      if (!cancelled && st.length) setStack([{ mid: target.mid, name: target.name || (mounts.find((m: Any) => String(m.id) === String(target.mid)) || {}).name || '存储', path: '' }, ...st])
      consume()
    }
    void walk()
    return () => { cancelled = true }
  }, [target])
  const cur = stack[stack.length - 1]
  const goBack = () => setStack((st: Any[]) => st.slice(0, -1))
  const content = (
    <>
      {(stack.length > 0 || !!title) && (
        <div className="mb-2 flex items-center gap-2">
          {stack.length > 0 && <button type="button" className="rounded-xl border border-current/15 px-3 py-1.5 text-sm" onClick={goBack}>‹ 返回</button>}
          <div className="min-w-0 flex-1">
            <div className="truncate text-[15px] font-semibold">{cur ? cur.name : (title || '存储目录')}</div>
            {!!stack.length && <div className="mt-0.5 break-all text-[11px] leading-4 text-[color:var(--text-3)]">{stack.map((x: Any) => x.name).join(' / ')}</div>}
          </div>
        </div>
      )}
      {!stack.length && (
        <div>
          {!!hint && <div className="mb-2 text-xs text-[color:var(--text-3)]">{hint}</div>}
          {mounts.map((m: Any) => (
            <button key={m.id} type="button" className="flex w-full items-center gap-2 border-b border-current/10 py-3 text-left text-sm last:border-b-0" onClick={() => setStack([{ mid: m.id, name: m.name, path: '' }])}>
              <MiddleEllipsis text={m.name} className="flex-1" />
              <span className="text-[10px] text-[color:var(--text-3)]">{m.fixed ? '本地' : m.type}</span>
              <span className="text-base leading-none opacity-50">›</span>
            </button>
          ))}
          {mounts.length === 0 && <div className="py-4 text-center text-xs text-[color:var(--text-3)]">还没有挂载，去设置里添加 115 / 夸克</div>}
        </div>
      )}
      {!!stack.length && (
        <div>
          {err && <div className="py-2 text-xs text-red-500">{err}</div>}
          {loading && <div className="py-2 text-xs text-[color:var(--text-3)]">加载中…</div>}
          {!loading && items !== null && items.length === 0 && !err && <div className="py-2 text-xs text-[color:var(--text-3)]">（空目录）</div>}
          {(items || []).map((it: Any) => it.dir === false ? (
            <div key={it.id || it.name} className="flex items-center gap-2 border-b border-current/5 px-1 py-3 text-sm text-[color:var(--text-3)] last:border-b-0">
              <MiddleEllipsis text={it.name} className="flex-1 text-[color:var(--text-3)]" />
              {it.size ? <span className="shrink-0 text-[10px] tabular-nums">{fmtSize(it.size)}</span> : null}
            </div>
          ) : (
            <button key={it.id || it.name} type="button" className="flex w-full items-center gap-2 border-b border-current/5 px-1 py-3 text-left text-sm last:border-b-0" onClick={() => setStack((st: Any[]) => [...st, { mid: cur.mid, name: it.name, path: it.id }])}>
              <MiddleEllipsis text={it.name} className="flex-1" />
              <span className="text-base leading-none opacity-50">›</span>
            </button>
          ))}
        </div>
      )}
    </>
  )
  return bare ? <div>{content}</div> : <Panel className="p-4">{content}</Panel>
}

const fieldCls =
  'field-input h-11 w-full min-w-0 rounded-[14px] border border-[color:var(--hairline)] bg-[#f5f5f7] px-3.5 text-[16px] text-[#1d1d1f] outline-none transition-[border-color,box-shadow,background-color] duration-150 focus:border-[var(--accent)] focus:bg-white focus:ring-2 focus:ring-[var(--accent)]/25 dark:bg-white/[0.06] dark:text-[#e8ecf5] dark:focus:bg-white/[0.10] '
const Sel = ({ label, value, onValueChange, options, className = '' }: Any) => {
  const [open, setOpen] = useState(false)
  const [pos, setPos] = useState<any>(null)
  const btnRef = useRef<any>(null)
  const opts = options || []
  const cur = opts.find((o: Any) => o.value === value) || opts[0]
  const toggle = () => {
    if (open) { setOpen(false); return }
    const r = btnRef.current ? btnRef.current.getBoundingClientRect() : { left: 12, bottom: 60, top: 20, width: 200 }
    const vh = (typeof window !== 'undefined' && window.visualViewport && window.visualViewport.height) || window.innerHeight
    const needH = Math.min(300, Math.max(1, opts.length) * 40 + 12)
    const below = vh - r.bottom - 12
    const above = r.top - 12
    // 只有下方真的放不下这次选项所需高度，且上方空间更大时才向上展开。
    const up = below < needH && above > below
    const maxH = Math.max(72, Math.min(300, up ? above : below))
    setPos({ left: Math.max(8, Math.min(r.left, window.innerWidth - 152)), width: Math.max(140, Math.min(r.width, window.innerWidth - 16)), top: up ? Math.max(8, r.top - maxH - 4) : Math.min(vh - maxH - 8, r.bottom + 4), maxH })
    setOpen(true)
  }
  useEffect(() => {
    if (!open) return
    const close = () => setOpen(false)
    window.addEventListener('scroll', close, true)
    window.addEventListener('resize', close)
    return () => { window.removeEventListener('scroll', close, true); window.removeEventListener('resize', close) }
  }, [open])
  return (
    <div className={'relative flex min-w-0 flex-col gap-1 ' + className}>
      {label ? <div className="text-xs font-medium opacity-80">{label}</div> : null}
      <button
        ref={btnRef}
        type="button"
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={toggle}
        className={fieldCls + ' flex items-center justify-between gap-2 text-left'}
      >
        <span className="min-w-0 flex-1 truncate">{cur ? cur.label : ''}</span>
        <svg viewBox="0 0 24 24" className={'size-4 shrink-0 opacity-60 transition-transform duration-200 ' + (open ? 'rotate-180' : '')} fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="m6 9 6 6 6-6" /></svg>
      </button>
      {open && pos && typeof document !== 'undefined' && createPortal(
        <>
          <div className="fixed inset-0 z-[9998]" onClick={() => setOpen(false)} />
          <div role="listbox" style={{ position: 'fixed', left: pos.left, top: pos.top, width: pos.width, maxHeight: pos.maxH }}
            className="z-[9999] overflow-y-auto rounded-[14px] border border-[color:var(--hairline)] bg-[color:var(--surface)] p-1 text-[color:var(--fg)] shadow-[0_12px_32px_rgba(0,0,0,.20)]">
            {opts.map((o: Any) => (
              <button
                key={o.value}
                type="button"
                role="option"
                aria-selected={o.value === value}
                className={'block w-full truncate rounded-[10px] px-3 py-2 text-left text-sm transition-colors ' + (o.value === value ? 'bg-black/[0.06] font-semibold dark:bg-white/[0.1]' : 'hover:bg-black/[0.04] dark:hover:bg-white/[0.06]')}
                onClick={() => { setOpen(false); if (o.value !== value) onValueChange && onValueChange(o.value) }}
              >
                {o.label}
              </button>
            ))}
          </div>
        </>,
        document.body
      )}
    </div>
  )
}

const Inp = ({ value, onValueChange, placeholder, className = '', clearable, ...rest }: Any) => (
  <input
    className={fieldCls + ' ' + className}
    placeholder={placeholder || ''}
    value={value ?? ''}
    onChange={(e: Any) => (onValueChange ? onValueChange(e.target.value) : rest.onChange && rest.onChange(e))}
  />
)

const Btn = ({ size = 'md', material, className = '', children, ...rest }: Any) => (
  <button
    type="button"
    className={
      (material === 'tinted'
        ? 'bg-[var(--accent)] text-white hover:brightness-105 '
        : 'bg-black/[0.05] text-[color:var(--fg)] hover:bg-black/[0.08] dark:bg-white/[0.08] dark:hover:bg-white/[0.12] ') +
      (size === 'sm' ? 'h-10 px-3.5 text-xs ' : 'h-11 px-4 text-sm ') +
      'inline-flex shrink-0 items-center justify-center gap-1.5 rounded-full font-semibold transition-[transform,background-color,filter] duration-150 active:scale-[0.96] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)] focus-visible:ring-offset-2 disabled:opacity-40 ' +
      className
    }
    {...rest}
  >
    {children}
  </button>
)

function JellyfinPlayerGuide({ onOpenSettings }: { onOpenSettings: () => void }) {
  const address = typeof window !== 'undefined' ? window.location.origin + '/jellyfin' : '/jellyfin'
  return (
    <section className="mt-4 rounded-[16px] border border-[color:var(--hairline)] bg-black/[0.02] p-4 dark:bg-white/[0.03]">
      <h3 className="mb-1 text-[15px] font-semibold">用 Jellyfin 播放器观看</h3>
      <p className="opacity-85">内置媒体服务就是 Jellyfin 兼容服务。先在设置里建好媒体用户，再把服务地址和账号填进 Jellyfin 播放器客户端就能观看。</p>
      <ol className="mt-2 list-inside list-decimal space-y-1 opacity-85">
        <li>打开「设置 → 内置媒体服务」。</li>
        <li>新建媒体用户（或选择已有用户），点「复制用户名」「复制密码」记下账号。</li>
        <li>点「复制服务地址」，当前地址是 <code className="break-all">{address}</code>。</li>
        <li>在 Jellyfin 播放器客户端（如 SenPlayer、Infuse 或 Jellyfin 官方 App）添加服务器，填入服务地址、用户名和密码登录。</li>
      </ol>
      <p className="mt-2 text-xs opacity-75">同一个媒体用户账号也可用于弹幕和直连播放。</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <Btn size="sm" onClick={() => copyText(address, '服务地址')}>复制服务地址</Btn>
        <Btn size="sm" material="tinted" onClick={onOpenSettings}>去设置</Btn>
      </div>
    </section>
  )
}

const Toggle = ({ checked, onChange, label, labelSide = 'right', disabled }: Any) => (
  <button
    type="button"
    role="switch"
    aria-checked={!!checked}
    disabled={disabled}
    onClick={() => onChange && onChange(!checked)}
    className="inline-flex min-h-11 items-center gap-3 text-left disabled:opacity-40"
  >
    {label && labelSide === 'left' ? <span className="text-sm font-medium">{label}</span> : null}
    <span className={'relative inline-flex h-7 w-12 shrink-0 items-center rounded-full transition-colors duration-200 ' + (checked ? 'bg-[var(--accent)]' : 'bg-black/15 dark:bg-white/20')}>
      <span
        className="absolute left-0.5 top-0.5 size-6 rounded-full bg-white transition-transform duration-300"
        style={{ transform: checked ? 'translateX(20px)' : 'translateX(0)', transitionTimingFunction: 'cubic-bezier(.34,1.56,.64,1)' }}
      />
    </span>
    {label && labelSide === 'right' ? <span className="text-sm font-medium">{label}</span> : null}
  </button>
)

const IMAGE_CACHE_RECENT_LIMIT = 30
const DANMU_HISTORY_RECENT_LIMIT = 30
const DANMU_HISTORY_MAX = 200
const HOME_PAGE_SIZE = 24

const applyDanmuEvent = (prev: Any, rec: Any) => {
  if (!rec || typeof rec !== 'object') return prev
  const list = Array.isArray(prev && prev.danmu_history) ? prev.danmu_history as Any[] : []
  let idx = rec.id ? list.findIndex((r: Any) => r && r.id === rec.id) : -1
  if (idx < 0 && rec.item_id) idx = list.findIndex((r: Any) => r && r.item_id === rec.item_id)
  let next: Any[]
  if (idx >= 0) {
    next = list.slice()
    next[idx] = { ...list[idx], ...rec }
  } else {
    next = [rec, ...list]
  }
  if (next.length > DANMU_HISTORY_MAX) next = next.slice(0, DANMU_HISTORY_MAX)
  return { ...(prev || {}), danmu_history: next }
}

const cnSeasonNum = (n: any) => {
  const v = Number(n || 1)
  const map: Record<number, string> = {1:'一',2:'二',3:'三',4:'四',5:'五',6:'六',7:'七',8:'八',9:'九',10:'十'}
  if (v <= 10) return map[v] || String(v)
  if (v < 20) return '十' + (map[v - 10] || '')
  return String(v)
}
const seasonBadgeText = (sn: any) => {
  const n = Number(sn || 0)
  return n > 0 ? '第' + cnSeasonNum(n) + '季' : ''
}
const seasonBadgeForWork = (w: any, seasons?: any[]): number | null => {
  const explicit = Number(w && w.season_number)
  if (Number.isFinite(explicit) && explicit > 0) return explicit
  const arr = (seasons || []).map((x) => Number(x)).filter((x) => Number.isFinite(x) && x > 0)
  if (arr.length === 1) return arr[0]
  const sm = Array.isArray(w && w.season_meta) ? w.season_meta : []
  if (sm.length === 1) return Number(sm[0].season) || null
  const ws = Array.isArray(w && w.seasons) ? w.seasons : []
  if (ws.length === 1) return Number(ws[0].season) || null
  return null
}
const seasonNumListOf = (w: any): number[] => {
  const list = Array.isArray(w && w.seasons) ? w.seasons : []
  const nums = list.map((sp: any) => Number(sp && sp.season)).filter((n): n is number => Number.isFinite(n) && n > 0)
  return Array.from(new Set<number>(nums)).sort((a, b) => a - b)
}
const currentSeasonOf = (w: any, q?: string | null): number => {
  const explicit = Number(w && w.season_number)
  if (Number.isFinite(explicit) && explicit > 0) return explicit
  if (q) {
    const sq = seasonForQuarter(w, q)
    if (sq != null && Number.isFinite(Number(sq)) && Number(sq) > 0) return Number(sq)
  }
  const nums = seasonNumListOf(w)
  if (nums.length) return nums[0]
  return 1
}
const workEpisodeCount = (w: any, seasons?: any[]): number => {
  const wanted = new Set((seasons || []).map((x) => Number(x)).filter((x) => Number.isFinite(x) && x > 0))
  if (!wanted.size) {
    const explicit = Number(w && w.season_number)
    if (Number.isFinite(explicit) && explicit > 0) wanted.add(explicit)
    else {
      const list0 = Array.isArray(w && w.seasons) ? w.seasons : []
      if (list0.length) {
        const sn0 = Number(list0[0] && list0[0].season)
        if (Number.isFinite(sn0) && sn0 > 0) wanted.add(sn0)
      }
    }
  }
  const counts = w && w.season_episode_counts && typeof w.season_episode_counts === 'object'
    ? w.season_episode_counts : null
  const list = Array.isArray(w && w.seasons) ? w.seasons : []
  if (wanted.size) {
    if (counts) {
      let sum = 0
      for (const [k, v] of Object.entries(counts)) {
        if (!wanted.has(Number(k))) continue
        sum += Number(v) || 0
      }
      if (sum > 0) return sum
    }
    let sum = 0
    for (const sp of list) {
      const sn = Number(sp && sp.season)
      if (!wanted.has(sn)) continue
      const eps = (sp && (sp.episodes || sp.eps)) || []
      sum += Array.isArray(eps) ? eps.length : 0
    }
    return sum
  }
  if (counts) {
    let sum = 0
    for (const [, v] of Object.entries(counts)) sum += Number(v) || 0
    if (sum > 0) return sum
  }
  let sum = 0
  for (const sp of list) {
    const eps = (sp && (sp.episodes || sp.eps)) || []
    sum += Array.isArray(eps) ? eps.length : 0
  }
  if (sum > 0) return sum
  return Number((w && w.episodes) || 0) || 0
}

const histDownloadType = (h: Any) => {
  const v = String((h && h.download_type) || '')
  if (v === 'quark') return '夸克离线'
  if (v === '115') return '115 离线'
  if (v === 'bili_115') return 'B站直下(115)'
  if (v === 'bili_local' || v === 'bili') return 'B站直下'
  if (v === 'local') return '本地下载'
  if (h && (h.quark_destination || (h.cloud_destination && h.cloud_destination.type === 'quark'))) return '夸克离线'
  if (h && h.cloud_destination) return '115 离线'
  if (h && (h.bili_kind || h.bili_job)) return h.bili_kind === '115' ? 'B站直下(115)' : 'B站直下'
  if (h && (h.downloader_id || h.layout)) return '本地下载'
  return ''
}

const fmtHistTime = (ts: number) => {
  if (!ts) return ''
  const d = new Date(Number(ts) * 1000)
  if (isNaN(d.getTime())) return ''
  const p = (n: number) => String(n).padStart(2, '0')
  return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes())
}

const seasonSuffix = (seasons?: any[]) => {
  const arr = Array.from(new Set((seasons || []).map((x) => Number(x)).filter((n) => Number.isFinite(n) && n > 0))).sort((a, b) => a - b)
  if (!arr.length) return ''
  if (arr.length === 1) return ' 第' + arr[0] + '季'
  return ' 第' + arr.join('/') + '季'
}

function initialTheme(): string {
  try {
    const attr = document.documentElement.getAttribute('data-theme')
    if (attr === 'light' || attr === 'dark') return attr
    const saved = localStorage.getItem('anifin_theme')
    if (saved === 'light' || saved === 'dark') return saved
  } catch (e) {}
  return (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark'
}

export default function App() {
  const [onboardingOpen, setOnboardingOpen] = useState(() => !hasSeenOnboarding())
  const [cfg, setCfg] = useState<Any>(null)
  const [about, setAbout] = useState<Any>(null)
  const [releaseNotice, setReleaseNotice] = useState(false)
  const [changelogHistoryOpen, setChangelogHistoryOpen] = useState(false)
  const [sortBy, setSortBy] = useState<string>(() => localStorage.getItem('anifin_home_sort') || 'updated')
  const [followTimeline, setFollowTimeline] = useState<Any>(null)
  const [detailSeason, setDetailSeason] = useState<number | null>(null)
  const detailReq = useRef(0)
  const [biliSt, setBiliSt] = useState<Any>(null)
  const loadBili = () => api('/api/bili/nav').then((r) => setBiliSt(r || { ok: false }))
  const [works, setWorks] = useState<Any[]>([])
  const [displayWorks, setDisplayWorks] = useState<Any[]>([])
  const [libraryLoaded, setLibraryLoaded] = useState(false)
  const [libraryScanning, setLibraryScanning] = useState(false)
  const [libraryPartial, setLibraryPartial] = useState(false)
  const [libraryTotal, setLibraryTotal] = useState(0)
  const [libraryHasMore, setLibraryHasMore] = useState(false)
  const [libraryLoadingMore, setLibraryLoadingMore] = useState(false)
  const [quarterCounts, setQuarterCounts] = useState<Any>(null)
  const [workIndex, setWorkIndex] = useState<Any[]>([])
  const [searchIndex, setSearchIndex] = useState<Any[]>([])
  const [searchIndexLoading, setSearchIndexLoading] = useState(false)
  const [startupReady, setStartupReady] = useState(false)
  const [recs, setRecs] = useState<Any[]>([])
  const [recView, setRecView] = useState<Any>(null)
  const [quarter, setQuarterState] = useState<string | null>(() => {
    try { return localStorage.getItem('anifin_home_quarter') || quarterForDate() } catch (e) { return quarterForDate() }
  })
  const setQuarter = (q: string | null) => {
    setQuarterState(q)
    try { if (q) localStorage.setItem('anifin_home_quarter', q) } catch (e) {}
  }
  const quarterRef = useRef<string | null>(quarter)
  quarterRef.current = quarter
  const sortRef = useRef(sortBy)
  sortRef.current = sortBy
  const worksRef = useRef<Any[]>([])
  const displayWorksRef = useRef<Any[]>([])
  const libraryScanningRef = useRef(false)
  const libLoadedKeyRef = useRef('')
  const libReqRef = useRef(0)
  const libInflightRef = useRef<{ key: string, promise: Promise<boolean> } | null>(null)
  const libraryPartialRef = useRef(false)
  const indexGenRef = useRef(0)
  const workIndexReqRef = useRef(false)
  const searchIndexReqRef = useRef(false)
  const [page, setPage] = useState<string>('home')
  const [cur, setCur] = useState<Any>(null)
  const [communityWork, setCommunityWork] = useState<Any>(null)
  const [follow, setFollow] = useState<Any[]>([])
  const [theme, setTheme] = useState<string>(() => initialTheme())
  const [notes, setNotes] = useState<Any[]>([])
  const [unread, setUnread] = useState(0)
  const [chOpen, setChOpen] = useState(false)
  const [chTarget, setChTarget] = useState<Any>(null)
  useEffect(() => {
    if (!chOpen) return
    const b = document.body.style.overflow, h = document.documentElement.style.overflow
    document.body.style.overflow = 'hidden'
    document.documentElement.style.overflow = 'hidden'
    return () => { document.body.style.overflow = b; document.documentElement.style.overflow = h }
  }, [chOpen])
  const [chSel, setChSel] = useState<string[]>([])
  const [chGroup, setChGroup] = useState<string>('')
  const [chSeason, setChSeason] = useState<number | null>(null)
  const chReq = useRef(0)
  const [channelOptions, setChannelOptions] = useState<Any[]>([])
  const [channelLoading, setChannelLoading] = useState(false)
  const [channelError, setChannelError] = useState('')
  const [chFollowError, setChFollowError] = useState('')
  const [dl, setDl] = useState<Any>({ tasks: [], history: [], danmu_history: [] })
  const optimisticDownloads = useRef<Any[]>([])
  const [mounts, setMounts] = useState<Any[]>([])
  const [logs, setLogs] = useState<string[]>([])
  const [heroIdx, setHeroIdx] = useState(0)
  const [metaJob, setMetaJob] = useState<Any>(null)
  const [qList, setQList] = useState<Any[]>([])
  const [jfUsers, setJfUsers] = useState<Any[]>([])
  const [jfNewName, setJfNewName] = useState('')
  const [jfNewPass, setJfNewPass] = useState('')
  const [jfMsg, setJfMsg] = useState('')
  const [qr, setQr] = useState<Any>(null)
  const [detailMenuOpen, setDetailMenuOpen] = useState(false)
  const [srcOpen, setSrcOpen] = useState(false)
  const [srcPlatform, setSrcPlatform] = useState('')
  const [srcRefresh, setSrcRefresh] = useState<Any>(null)
  const [chLocalEpisodes, setChLocalEpisodes] = useState<Any[]>([])
  const [chStarted, setChStarted] = useState(false)
  const srcRefreshPoll = useRef<Any>(null)
  const srcRefreshHandled = useRef<string>('')
  const srcTaskApplyRef = useRef<Any>(null)
  const srcRefreshTaskId = useRef<string>('')
  const srcRefreshWorkId = useRef<string>('')
  const srcRefreshSeq = useRef<number>(0)
  const srcRefreshSession = useRef<number>(0)
  const [videoPopup, setVideoPopup] = useState<Any>(null)
  const [episodeVerifyStatus, setEpisodeVerifyStatus] = useState<Any>(null)
  const [episodeVerifyPollKey, setEpisodeVerifyPollKey] = useState(0)
  const [storageTarget, setStorageTarget] = useState<Any>(null)
  const [metaAnalysisOpen, setMetaAnalysisOpen] = useState(false)

  const [metaHist, setMetaHist] = useState<Any[]>([])
  const [metaHistOpen, setMetaHistOpen] = useState(false)
  const [metaLabels, setMetaLabels] = useState<Any>({})
  const [danmuOpen, setDanmuOpen] = useState(false)
  const [imageCache, setImageCache] = useState<Any>({ items: [], total: 0, count: 0, total_bytes: 0 })
  const [imageCacheSummary, setImageCacheSummary] = useState<Any>(null)
  const [imageCacheOpen, setImageCacheOpen] = useState(false)
  const [imageCacheLoading, setImageCacheLoading] = useState(false)
  const [imageCacheError, setImageCacheError] = useState('')
  const imageCacheOpenRef = useRef(false)
  const imageCacheReq = useRef(0)
  const [skip, setSkip] = useState<Any>({})
  const [epOpen, setEpOpen] = useState<string>('')
  const [wiz, setWiz] = useState<Any>({ open: false })
  const [confirmDlg, setConfirmDlg] = useState<Any>(null)
  const [banner, setBanner] = useState('')
  const [settingsDirty, setSettingsDirty] = useState(false)
  const [navDir, setNavDir] = useState('fade')
  const tabRefs = useRef<Any>({})
  const [navHL, setNavHL] = useState<Any>({ x: 0, y: 0, w: 0, h: 0, ready: false })
  const bannerTimer = useRef<Any>(null)
  useEffect(() => { setDetailMenuOpen(false); setSrcOpen(false); setSrcPlatform('') }, [cur && cur.id, detailSeason])
  useEffect(() => {
    if (!videoPopup || !cur || !cur.id) { setEpisodeVerifyStatus(null); return }
    let alive = true
    let timer: Any = null
    let failedAttempts = 0
    const retry = () => {
      failedAttempts += 1
      if (failedAttempts >= 5) {
        setEpisodeVerifyStatus({ state: 'failed', updated_at: Date.now() / 1000 })
        return
      }
      timer = setTimeout(poll, 900)
    }
    const poll = async () => {
      const qs = '?id=' + encodeURIComponent(String(cur.id)) + '&season=' + encodeURIComponent(String(videoPopup.season || 1)) + '&ep=' + encodeURIComponent(String(videoPopup.ep || 0))
      try {
        const r = await api('/api/work/verify_episode/status' + qs)
        if (!alive) return
        if (!r || !r.ok) { retry(); return }
        failedAttempts = 0
        const status = r.status || { state: 'missing' }
        setEpisodeVerifyStatus(status)
        if (status.state === 'in_progress') timer = setTimeout(poll, 900)
      } catch (e) {
        if (alive) retry()
      }
    }
    void poll()
    return () => { alive = false; if (timer) clearTimeout(timer) }
  }, [videoPopup && videoPopup.season, videoPopup && videoPopup.ep, cur && cur.id, episodeVerifyPollKey])
  useEffect(() => {
    const h = (e: Any) => {
      const t = e && e.detail && e.detail.text
      if (!t) return
      setBanner(String(t))
      clearTimeout(bannerTimer.current)
      bannerTimer.current = setTimeout(() => setBanner(''), 2600)
    }
    window.addEventListener('anifin-banner', h as Any)
    return () => window.removeEventListener('anifin-banner', h as Any)
  }, [])
  const [noteOpen, setNoteOpen] = useState(false)
  const [newVer, setNewVer] = useState(false)
  const verRef = useRef<string>('')
  const refreshVersion = () => {
    try {
      const t = localStorage.getItem('anifin_theme') || theme
      document.documentElement.setAttribute('data-theme', t)
      document.documentElement.style.colorScheme = t
    } catch (e) {}
    try {
      const u = new URL(location.href)
      u.searchParams.set('_v', String(Date.now()))
      location.replace(u.toString())
    } catch (e) { location.reload() }
  }

  useEffect(() => {
    const apply = () => {
      const heroEl = document.querySelector('main .touch-pan-y')
      const heroH = heroEl ? heroEl.getBoundingClientRect().height : 0
      const overHero = page === 'home' && (window.scrollY || 0) < heroH * 0.55
      const style = overHero ? 'white' : (theme === 'dark' ? 'white' : 'black')
      try { (window as Any).__anifinSetStatusStyle && (window as Any).__anifinSetStatusStyle(style) } catch (e) {}
    }
    apply()
    if (page === 'home') {
      window.addEventListener('scroll', apply, { passive: true })
      return () => window.removeEventListener('scroll', apply)
    }
  }, [page, theme])

  // 切页 / 换主题后强制玻璃控件重绘（否则 WebGL 玻璃沿用上一页的背景快照，表现为按钮残留旧背景）
  useEffect(() => {
    const refresh = () => {
      try { window.dispatchEvent(new Event('scroll')) } catch (e) {}
      try { document.querySelectorAll('[data-glass-host]').forEach((el) => el.dispatchEvent(new Event('glass-measure'))) } catch (e) {}
    }
    const t1 = setTimeout(refresh, 60)
    const t2 = setTimeout(refresh, 260)
    const t3 = setTimeout(refresh, 650)
    const t4 = setTimeout(refresh, 900)
    return () => { clearTimeout(t1); clearTimeout(t2); clearTimeout(t3); clearTimeout(t4) }
  }, [page, theme, quarter, heroIdx])

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme)
    document.documentElement.style.colorScheme = theme
    try { localStorage.setItem('anifin_theme', theme) } catch (e) {}
    try {
      const bar = (window as Any).__anifinSetBar
      if (typeof bar === 'function') bar(theme === 'dark' ? '#0a0c12' : '#f5f5f7')
    } catch (e) {}
  }, [theme])

  const loadFollow = () => {
    const a = api('/api/follow').then((d) => { if (d.ok) setFollow(d.follow || []) })
    const b = api('/api/follow/timeline').then((d) => { if (d && d.ok) setFollowTimeline(d) })
    return Promise.all([a, b])
  }
  const loadAbout = () => api('/api/about').then((d) => { if (d && d.ok) setAbout(d) })
  useEffect(() => {
    const version = String(about?.version || '')
    if (!version || !about?.current_changelog) return
    try {
      if (localStorage.getItem('anifin_last_seen_changelog_version') !== version) setReleaseNotice(true)
    } catch (e) {}
  }, [about])
  const closeReleaseNotice = () => {
    try { if (about?.version) localStorage.setItem('anifin_last_seen_changelog_version', String(about.version)) } catch (e) {}
    setReleaseNotice(false)
  }
  const loadNotes = () => api('/api/notifications').then((d) => { if (d.ok) { setNotes(d.items || []); setUnread(d.unread || 0) } })
  const resetLibraryIndexes = () => {
    indexGenRef.current += 1
    workIndexReqRef.current = false
    searchIndexReqRef.current = false
    setWorkIndex([])
    setSearchIndex([])
    setSearchIndexLoading(false)
  }
  const fetchLibraryHome = (opts: { force?: boolean, append?: boolean, quarter?: string | null, sort?: string, skipLoaded?: boolean } = {}): Promise<boolean> => {
    if (opts.force) resetLibraryIndexes()
    const q = String(opts.quarter || quarterRef.current || quarterForDate())
    const sort = opts.sort || sortRef.current || 'updated'
    const key = q + '|' + sort
    if (!opts.append && !opts.force && opts.skipLoaded && libraryPartialRef.current && libLoadedKeyRef.current === key) {
      return Promise.resolve(libraryScanningRef.current)
    }
    if (!opts.append && !opts.force && libInflightRef.current && libInflightRef.current.key === key) {
      return libInflightRef.current.promise
    }
    const params = new URLSearchParams({
      view: 'home', quarter: q, sort,
      offset: String(opts.append ? worksRef.current.length : 0),
      limit: String(HOME_PAGE_SIZE),
    })
    if (opts.force) params.set('force', '1')
    const reqId = ++libReqRef.current
    const promise = api('/api/library?' + params.toString()).then((d) => {
      if (reqId !== libReqRef.current) return false
      if (!d || !d.ok) return false
      const items = Array.isArray(d.works) ? d.works : []
      const partial = !!d.partial
      const scanning = !!d.scanning
      libraryPartialRef.current = partial
      setLibraryPartial(partial)
      if (partial) {
        const total = Number(d.total || 0)
        setLibraryTotal(total)
        setLibraryHasMore(!!d.has_more)
        if (d.quarter_counts && typeof d.quarter_counts === 'object') setQuarterCounts(d.quarter_counts)
        if (Array.isArray(d.quarters) && d.quarters.length) setQList(d.quarters)
        if (d.quarter && d.quarter !== quarterRef.current) {
          quarterRef.current = d.quarter
          setQuarterState(d.quarter)
          try { localStorage.setItem('anifin_home_quarter', d.quarter) } catch (e) {}
        }
        if (opts.append) {
          const nextW = [...worksRef.current, ...items]
          const nextD = [...displayWorksRef.current, ...items]
          worksRef.current = nextW
          displayWorksRef.current = nextD
          setWorks(nextW)
          setDisplayWorks(nextD)
        } else {
          worksRef.current = items
          displayWorksRef.current = items
          setWorks(items)
          setDisplayWorks(items)
        }
        libLoadedKeyRef.current = (items.length > 0 || !scanning) ? String(d.quarter || q) + '|' + sort : ''
      } else {
        setLibraryTotal(0)
        setLibraryHasMore(false)
        setQuarterCounts(null)
        const disp = Array.isArray(d.display_works) ? d.display_works : items
        worksRef.current = items
        displayWorksRef.current = disp
        setWorks(items)
        setDisplayWorks(disp)
        libLoadedKeyRef.current = ''
      }
      libraryScanningRef.current = scanning
      setLibraryScanning(scanning)
      setLibraryLoaded(true)
      if (libInflightRef.current && libInflightRef.current.promise === promise) libInflightRef.current = null
      return scanning
    })
    if (!opts.append && !opts.force) libInflightRef.current = { key, promise }
    return promise.finally(() => {
      if (libInflightRef.current && libInflightRef.current.promise === promise) libInflightRef.current = null
    })
  }
  const loadLibrary = (force = false) => fetchLibraryHome({ force })
  const loadMoreLibrary = async () => {
    if (libraryLoadingMore || !libraryHasMore) return
    setLibraryLoadingMore(true)
    try { await fetchLibraryHome({ append: true, quarter: quarterRef.current, sort: sortRef.current }) }
    finally { setLibraryLoadingMore(false) }
  }
  const loadWorkIndex = async () => {
    if (!libraryPartial || workIndexReqRef.current) return
    workIndexReqRef.current = true
    const gen = indexGenRef.current
    const d = await api('/api/library?view=index&fields=map')
    if (gen !== indexGenRef.current) return
    if (d && d.ok && Array.isArray(d.works)) setWorkIndex(d.works)
    else workIndexReqRef.current = false
  }
  const loadSearchIndex = async () => {
    if (!libraryPartial || searchIndexReqRef.current) return
    searchIndexReqRef.current = true
    setSearchIndexLoading(true)
    const gen = indexGenRef.current
    try {
      const d = await api('/api/library?view=index&fields=search')
      if (gen !== indexGenRef.current) return
      if (d && d.ok && Array.isArray(d.works)) setSearchIndex(d.works)
      else searchIndexReqRef.current = false
    } finally {
      if (gen === indexGenRef.current) setSearchIndexLoading(false)
    }
  }
  const loadRecs = () => api('/api/recommendations').then((d) => {
    if (d && d.ok) { setRecs(d.items || []); return d.items || [] }
    return []
  })
  const loadMounts = () => api('/api/mounts').then((d) => d.ok && setMounts(d.mounts || []))
  const loadQList = () => api('/api/quarters').then((d) => d.ok && setQList(d.quarters || []))
  const loadJfUsers = () => api('/api/jellyfin/users?with_secrets=1').then((d) => { if (d.ok) setJfUsers(d.users || []) })
  const loadMetaJob = () => api('/api/meta/job').then((d) => { if (d.ok) { setMetaJob(d.current || null); setMetaHist(d.history || []); setMetaLabels(d.labels || {}) } })
  const loadImageCacheSummary = () => api('/api/image-cache/summary').then((d) => {
    if (d && d.ok) setImageCacheSummary(d)
    else setImageCacheSummary({ count: 0, total_bytes: 0, exists: false })
  }).catch(() => setImageCacheSummary({ count: 0, total_bytes: 0, exists: false }))
  const loadImageCache = async (showLoading = true) => {
    const reqId = ++imageCacheReq.current
    if (showLoading) setImageCacheLoading(true)
    setImageCacheError('')
    try {
      const d = await api('/api/image-cache/list?offset=0&limit=' + IMAGE_CACHE_RECENT_LIMIT)
      if (reqId !== imageCacheReq.current) return
      if (d && d.ok) {
        setImageCache(d)
        setImageCacheSummary({ count: Number(d.total ?? d.count ?? 0), total_bytes: d.total_bytes, exists: d.exists })
      } else setImageCacheError((d && d.error) || '加载失败')
    } catch (e) {
      if (reqId === imageCacheReq.current) setImageCacheError('加载失败')
    } finally {
      if (reqId === imageCacheReq.current) setImageCacheLoading(false)
    }
  }
  const refreshDownloads = async () => {
    try {
      const d = await api('/api/downloads')
      if (d && d.ok) {
        const tasks = d.tasks || []
        const history = d.history || []
        const realKeys = new Set([...tasks, ...history.filter((x: Any) => !['failed', 'cancelled', 'canceled'].includes(String(x.status || '').toLowerCase()))].filter((x: Any) => x.work && x.ep).map((x: Any) => String(x.work) + ':' + String(x.season || 1) + ':' + String(x.ep)))
        optimisticDownloads.current = optimisticDownloads.current.filter((x: Any) => x.ep
          ? !realKeys.has(String(x.work) + ':' + String(x.season || 1) + ':' + String(x.ep))
          : ![...tasks, ...history].some((item: Any) => String(item.work || '') === String(x.work) && Number(item.season || 1) === Number(x.season || 1)))
        const pending = optimisticDownloads.current.filter((x: Any) => x.ep || !history.some((h: Any) => h.work === x.work && h.title === x.title))
        setDl((prev: Any) => ({ ...(prev || {}), ...d, history: [...pending, ...history] }))
      }
    } catch (e) {}
  }
  const showDownloadPlaceholder = (workId: string, season: number, ep: number, name = '') => {
    const work = works.find((w: Any) => String(w.id) === String(workId))
    const row = { work: String(workId), work_name: (work && work.title) || name || '下载任务', season, ep,
      status: 'searching', state: '请求已发送，等待任务入队…', at: Date.now() / 1000, _optimistic: true }
    optimisticDownloads.current = [row, ...optimisticDownloads.current.filter((x: Any) => !(x.work === row.work && x.season === season && x.ep === ep))]
    setDl((prev: Any) => {
      const history = (prev && prev.history) || []
      const tasks = (prev && prev.tasks) || []
      const key = row.work + ':' + String(row.season || 1) + ':' + String(row.ep)
      return { ...(prev || {}), tasks: tasks.filter((t: Any) => String(t.work || '') + ':' + String(t.season || 1) + ':' + String(t.ep || '') !== key), history: [row, ...history.filter((h: Any) =>
        String(h.work || '') + ':' + String(h.season || 1) + ':' + String(h.ep || '') !== key)] }
    })
  }
  const showSourcePlaceholder = (workId: string, season: number, label: string) => {
    const work = works.find((w: Any) => String(w.id) === String(workId))
    const placeholderId = 'source:' + String(workId) + ':' + String(season) + ':' + Date.now() + ':' + Math.random().toString(36).slice(2)
    const row = { work: String(workId), work_name: (work && work.title) || '下载任务', title: label || '整季来源下载', season,
      status: 'searching', state: '请求已发送，等待任务入队…', at: Date.now() / 1000, _optimistic: true, _optimistic_id: placeholderId }
    optimisticDownloads.current = [row, ...optimisticDownloads.current]
    setDl((prev: Any) => ({ ...(prev || {}), tasks: (prev && prev.tasks) || [], history: [row, ...((prev && prev.history) || [])] }))
    return placeholderId
  }
  const clearSourcePlaceholder = (placeholderId: string) => {
    optimisticDownloads.current = optimisticDownloads.current.filter((x: Any) => x._optimistic_id !== placeholderId)
    setDl((prev: Any) => ({ ...(prev || {}), history: ((prev && prev.history) || []).filter((h: Any) => h._optimistic_id !== placeholderId) }))
  }
  const failDownloadPlaceholder = (workId: string, season: number, ep: number, error: string) => {
    const key = String(workId) + ':' + String(season || 1) + ':' + String(ep)
    optimisticDownloads.current = optimisticDownloads.current.filter((x: Any) => String(x.work) + ':' + String(x.season || 1) + ':' + String(x.ep) !== key)
    setDl((prev: Any) => ({ ...(prev || {}), history: ((prev && prev.history) || []).map((h: Any) =>
      String(h.work || '') + ':' + String(h.season || 1) + ':' + String(h.ep || '') === key
        ? { ...h, status: 'failed', error, state: error } : h) }))
  }
  const refreshDownloadsPage = () => Promise.all([
    refreshDownloads(),
    loadMetaJob(),
    loadImageCacheSummary(),
    imageCacheOpenRef.current ? loadImageCache(false) : Promise.resolve(),
  ])

  useEffect(() => {
    const check = async () => {
      let d: Any = null
      try { const r = await fetch('/api/version', { cache: 'no-store' }); d = await r.json() } catch (e) { return }
      if (!d || !d.ok || !d.v) return
      if (!verRef.current) { verRef.current = d.v; return }
      if (d.v !== verRef.current) setNewVer(true)
    }
    check()
    const t = setInterval(check, 60000)
    const onVis = () => { if (!document.hidden) check() }
    document.addEventListener('visibilitychange', onVis)
    return () => { clearInterval(t); document.removeEventListener('visibilitychange', onVis) }
  }, [])

  useEffect(() => {
    (async () => {
      const st = await api('/api/state')
      if (st && st.ok) setCfg(st.config || {})
      await Promise.all([loadLibrary(), loadFollow(), loadNotes(), loadBili(), loadAbout(), loadRecs()])
    })()
  }, [])

  useEffect(() => {
    let active = true
    let timer: ReturnType<typeof setTimeout>
    const check = async () => {
      const st = await api('/api/startup')
      if (!active) return
      if (st && st.state === 'ready') {
        setStartupReady(true)
        let [scanning] = await Promise.all([fetchLibraryHome({ skipLoaded: true }), loadQList()])
        if (active && scanning && !libraryPartialRef.current) {
          scanning = await fetchLibraryHome({ quarter: quarterRef.current, sort: sortRef.current })
        }
        if (active && scanning) timer = setTimeout(checkScan, 3000)
      } else if (st && st.ok && !st.state) {
        setStartupReady(true)
      } else if (!st || !st.ok || st.state === 'initializing' || st.state === 'retrying') {
        timer = setTimeout(check, 800)
      } else {
        setStartupReady(true)
      }
    }
    const checkScan = async () => {
      const scanning = await fetchLibraryHome({ quarter: quarterRef.current, sort: sortRef.current })
      if (active && scanning) timer = setTimeout(checkScan, 3000)
    }
    check()
    return () => { active = false; clearTimeout(timer) }
  }, [])

  useEffect(() => {
    let active = true
    let throttleTimer: ReturnType<typeof setTimeout> | null = null
    let downloadsRefreshTimer: ReturnType<typeof setTimeout> | null = null
    let downloadsRefreshInFlight = false
    let downloadsRefreshPending = false
    let dirty = false
    const refresh = () => {
      loadNotes()
      if (page === 'downloads') {
        refreshDownloadsPage()
      } else if (page === 'home') {
        loadLibrary()
        loadRecs()
      } else if (page === 'follow') {
        loadFollow()
      }
    }
    const scheduleRefresh = () => {
      if (throttleTimer) { dirty = true; return }
      throttleTimer = setTimeout(() => {
        throttleTimer = null
        if (active && !document.hidden) refresh()
        if (dirty) { dirty = false; scheduleRefresh() }
      }, 400)
    }
    const scheduleDownloadsRefresh = () => {
      if (downloadsRefreshInFlight) { downloadsRefreshPending = true; return }
      if (downloadsRefreshTimer) return
      downloadsRefreshTimer = setTimeout(async () => {
        downloadsRefreshTimer = null
        if (!active) return
        if (document.hidden) { downloadsRefreshPending = true; return }
        downloadsRefreshInFlight = true
        try { await Promise.all([refreshDownloads(), loadNotes()]) } catch (e) {}
        finally {
          downloadsRefreshInFlight = false
          if (downloadsRefreshPending) {
            downloadsRefreshPending = false
            scheduleDownloadsRefresh()
          }
        }
      }, 100)
    }
    let es: EventSource | null = null
    try {
      es = new EventSource('/api/events')
      es.addEventListener('change', () => {
        if (document.hidden) {
          if (page === 'downloads') downloadsRefreshPending = true
          return
        }
        if (page === 'downloads') scheduleDownloadsRefresh()
        else scheduleRefresh()
      })
      es.addEventListener('source-refresh', (ev: Any) => {
        try {
          const t = JSON.parse((ev && ev.data) || '{}')
          if (t && srcTaskApplyRef.current) srcTaskApplyRef.current(t)
        } catch (e) {}
      })
      es.addEventListener('danmu-download', (ev: Any) => {
        if (document.hidden) return
        let rec: Any = null
        try { rec = JSON.parse((ev && ev.data) || '{}') } catch (e) {}
        if (rec && (rec.id || rec.seq || rec.item_id)) setDl((prev: Any) => applyDanmuEvent(prev, rec))
        else scheduleRefresh()
      })
    } catch (e) {}
    const onVis = () => {
      if (!active || document.hidden) return
      if (page === 'downloads' && downloadsRefreshPending) {
        downloadsRefreshPending = false
        scheduleDownloadsRefresh()
      } else refresh()
    }
    document.addEventListener('visibilitychange', onVis)
    const poll = page === 'downloads'
      ? setInterval(() => { if (active && !document.hidden) refresh() }, 15000)
      : null
    return () => {
      active = false
      clearTimeout(throttleTimer)
      clearTimeout(downloadsRefreshTimer)
      clearInterval(poll)
      try { es?.close() } catch (e) {}
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [page])

  useEffect(() => {
    if (!qr || !qr.open || !qr.poll) return
    const pollUrl = qr.poll
    const t = setInterval(async () => {
      const s = await api(pollUrl)
      if (!s) return
      if (s.state === 1) setQr((q: Any) => (q && q.poll ? { ...q, msg: '已扫码，请在手机上确认…' } : q))
      if (s.state === 2) {
        clearInterval(t)
        const after = qr.after
        const cl = s.client || {}
        const actual = cl.label ? (' · 实际登录端：' + cl.label + (cl.ssoent ? '（' + cl.ssoent + '）' : '') + (s.matched === false ? '，与所选端不一致' : '')) : ''
        const quarkNote = qr.kind === 'quark' && s.login_mode === 'tv' ? ' · TV 端登录仅浏览/播放，不支持离线下载，下载请改用网页版扫码' : ''
        setQr((q: Any) => ({ ...(q || {}), open: false, poll: '' }))
        showBanner((qr.okMsg || '登录成功') + actual + quarkNote)
        api('/api/state').then((st) => { if (st && st.ok) setCfg(st.config || {}) })
        if (qr.kind === 'bili') { loadLibrary(true); loadBili() }
        if (typeof after === 'function') after()
      }
      if (s.state === -1) { clearInterval(t); setQr((q: Any) => ({ ...q, msg: s.msg || '二维码已过期，请重新获取', poll: '' })) }
      if (s.msg && s.state === 0) setQr((q: Any) => ({ ...q, msg: s.msg }))
    }, 2500)
    return () => clearInterval(t)
  }, [qr && qr.poll])

  useEffect(() => { try { localStorage.setItem('anifin_home_sort', sortBy) } catch (e) {} }, [sortBy])
  useEffect(() => { try { if (quarter) localStorage.setItem('anifin_home_quarter', quarter) } catch (e) {} }, [quarter])
  useEffect(() => {
    if (!libraryLoaded || !libraryPartial) return
    const q = quarter || quarterForDate()
    if (libLoadedKeyRef.current === q + '|' + sortBy) return
    void fetchLibraryHome({ quarter: q, sort: sortBy })
  }, [quarter, sortBy, libraryLoaded, libraryPartial])
  const filterKey = JSON.stringify((cfg && cfg.filter) || {})
  const prevFilterKeyRef = useRef<string | null>(null)
  useEffect(() => {
    if (!cfg) return
    if (prevFilterKeyRef.current === null) { prevFilterKeyRef.current = filterKey; return }
    if (prevFilterKeyRef.current === filterKey) return
    prevFilterKeyRef.current = filterKey
    resetLibraryIndexes()
    setRecs([])
    loadRecs()
  }, [cfg, filterKey])
  useEffect(() => {
    if (!libraryPartial || workIndex.length) return
    if (page === 'downloads' || page === 'follow' || page === 'detail') void loadWorkIndex()
  }, [page, libraryPartial, workIndex.length])
  const sortWorks = (arr: Any[]) => {
    const out = [...arr]
    if (libraryPartial) return out
    const num = (v: Any) => parseFloat(v) || 0
    if (sortBy === 'rating') out.sort((a, b) => num(b.rating) - num(a.rating) || (b.updated || 0) - (a.updated || 0))
    else if (sortBy === 'rating_asc') out.sort((a, b) => num(a.rating) - num(b.rating) || (b.updated || 0) - (a.updated || 0))
    else if (sortBy === 'title') out.sort((a, b) => String(a.title || '').localeCompare(String(b.title || ''), 'zh-Hans-CN'))
    else if (sortBy === 'title_desc') out.sort((a, b) => String(b.title || '').localeCompare(String(a.title || ''), 'zh-Hans-CN'))
    else if (sortBy === 'episodes') out.sort((a, b) => (parseInt(b.episodes, 10) || 0) - (parseInt(a.episodes, 10) || 0) || (b.updated || 0) - (a.updated || 0))
    else out.sort((a, b) => (b.updated || 0) - (a.updated || 0))
    return out
  }
  const quarters = useMemo(() => {
    // 首页季度下拉以实际存在的季度目录为准；分集播出日期（连载多年的作品）不能制造出不存在的历史季度
    const dirNames = (qList || []).map((x: Any) => String(x && x.name || '')).filter((x) => /^\d{4}年-(冬季番|春季番|夏季番|秋季番)$/.test(x))
    if (dirNames.length) return Array.from(new Set(dirNames)).sort((a, b) => qkey(b) - qkey(a))
    const set = new Set<string>()
    works.forEach((w) => { quarterListOf(w).forEach((q) => { if (parseInt(q, 10) >= 2000) set.add(q) }) })
    return Array.from(set).sort((a, b) => qkey(b) - qkey(a))
  }, [qList, works])
  const quarterSet = useMemo(() => new Set(quarters), [quarters])
  useEffect(() => {
    if (!quarters.length) return
    if (!quarter || !quarters.includes(quarter)) {
      const cur = quarterForDate()
      setQuarter(quarters.includes(cur) ? cur : quarters[0])
    }
  }, [quarters, quarter])

  const workLookup = workIndex.length ? workIndex : (searchIndex.length ? searchIndex : works)
  const qw = useMemo(() => sortWorks(displayWorks.filter((w) => inQuarter(w, quarter))), [displayWorks, quarter, sortBy, libraryPartial])
  const list = qw.length ? qw : sortWorks(displayWorks)
  const recWorks = useMemo(() => {
    const byId = new Map([...works, ...workLookup].map((w: Any) => [String(w.id), w]))
    const out: Any[] = []
    const seen = new Set<string>()
    for (const r of (recs || []) as Any[]) {
      const wid = String((r && (r.work_id || r.id)) || '')
      if (!wid || seen.has(wid)) continue
      const base = byId.get(wid)
      // 服务端已过滤集合：首页/索引里的作品，或服务端明确标记可见的推荐作品。
      if (!base && !(r && r.visible === true && r.work)) continue
      const src = base || (r && r.work)
      if (!src) continue
      seen.add(wid)
      out.push({ ...src, _rec: r })
    }
    return out.slice(0, 12)
  }, [recs, works, workLookup])
  const heroPool = useMemo(() => {
    const recIds = new Set(recWorks.map((w: Any) => String(w.id)))
    const baseList = list.filter((w) => !recIds.has(String(w.id)))
    const withImg = baseList.filter((w) => w.has_poster || w.poster)
    const fan = withImg.filter((w) => w.has_fanart)
    const basePool = (fan.length ? fan.concat(withImg.filter((w) => !w.has_fanart)) : withImg).slice(0, 8)
    if (!recWorks.length) return basePool
    return [...recWorks, ...basePool].slice(0, Math.max(8, recWorks.length))
  }, [list, recWorks])
  const timelineEntries = useMemo(() => {
    const defs = followTimeline && Array.isArray(followTimeline.entries) ? followTimeline.entries : []
    if (defs.length) return defs
    return follow.map((f) => {
      const w = workLookup.find((x) => String(x.id) === String(f.id)) || { id: f.id, title: f.name || f.id }
      return { ...f, id: f.id, name: f.name || w.title, added: f.added || 0,
        work: w, quarters: quarterListOf(w).map((q) => ({ quarter: q, weekday: null, air_start: '' })) }
    })
  }, [followTimeline, follow, workLookup])
  const addedEntries = useMemo(() => [...timelineEntries].sort((a, b) => (b.added || 0) - (a.added || 0)), [timelineEntries])
  const quarterGroups = useMemo(() => {
    const map = new Map<string, Any[]>()
    timelineEntries.forEach((e) => {
      const directoryQuarter = pathQuarterOf(e.work || {})
      const seen = new Set<string>()
      ;((e.quarters || []) as Any[]).forEach((q) => {
        if (!q || !q.quarter || seen.has(q.quarter)) return
        if (directoryQuarter && q.quarter !== directoryQuarter) return
        if (quarterSet.size && !quarterSet.has(q.quarter)) return
        seen.add(q.quarter)
        const arr = map.get(q.quarter) || []
        arr.push({ e, weekday: q.weekday, air_start: q.air_start || '', seasons: q.seasons || [] })
        map.set(q.quarter, arr)
      })
    })
    return Array.from(map.entries()).sort((a, b) => qkey(b[0]) - qkey(a[0]))
  }, [timelineEntries, quarterSet])
  const currentQuarter = (followTimeline && followTimeline.current_quarter) || ''
  const recsKey = (recs || []).map((r: Any) => String((r && (r.id || r.work_id)) || '') + ':' + String((r && r.updated_at) || 0)).join('|')
  useEffect(() => { setHeroIdx(0) }, [quarter, recsKey])
  const [heroPaused, setHeroPaused] = useState(false)
  const [heroDx, setHeroDx] = useState(0)
  const [heroPull, setHeroPull] = useState(0)
  const [pagePull, setPagePull] = useState(0)
  const pagePullRef = useRef(0)
  const pageTouch = useRef<Any>({ sx: 0, sy: 0, dragging: false, axis: '', moved: false })
  const heroTouch = useRef<Any>({ sx: 0, sy: 0, dragging: false, axis: '', moved: false })
  useEffect(() => {
    if (heroPool.length < 2) return
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    if (heroPaused) return
    const t = setInterval(() => { if (!document.hidden) setHeroIdx((i) => (i + 1) % heroPool.length) }, 6000)
    return () => clearInterval(t)
  }, [heroPool.length, heroPaused])

  const scanSegments = () => post('/api/jellyfin/segments/scan', {}).then((r) =>
    showBanner(r.ok ? '已触发媒体库片头片尾扫描' : '失败：' + (r.error || '')))

  const retryDownloads = async (items: Any[]) => {
    const list = (items || []).filter((h: Any) => h && h.work && Number(h.ep || 0) > 0)
    if (!list.length) { showBanner('没有可重试的失败项'); return }
    let ok = 0; const errs: string[] = []; const refreshing: string[] = []
    for (const h of list) {
      try {
        showDownloadPlaceholder(String(h.work), Number(h.season || 1) || 1, Number(h.ep), h.name || h.title || '')
        const r = await post('/api/work/download_episode', { id: String(h.work), season: Number(h.season || 1) || 1, ep: Number(h.ep), retry: true })
        if (r && r.ok) {
          ok += 1
          if (r.refreshing) refreshing.push((h.title || ('E' + h.ep)) + '：' + (r.message || '已触发来源刷新，正在刷新'))
        } else {
          const error = (r && r.error) || '失败'
          failDownloadPlaceholder(String(h.work), Number(h.season || 1) || 1, Number(h.ep), error)
          errs.push((h.title || ('E' + h.ep)) + '：' + error)
        }
      } catch (e) {
        failDownloadPlaceholder(String(h.work), Number(h.season || 1) || 1, Number(h.ep), '请求失败')
        errs.push((h.title || ('E' + h.ep)) + '：请求失败')
      }
    }
    showBanner(refreshing.length ? (refreshing.join('；') + (errs.length ? ('；' + errs.length + ' 个失败') : ''))
      : ok ? ('已重新触发 ' + ok + ' 个失败项' + (errs.length ? ('，' + errs.length + ' 个失败') : ''))
        : ('重试失败：' + (errs[0] || '请求失败')))
    await refreshDownloads()
  }
  const openDetail = async (id: string, season?: number | null) => {
    const reqId = ++detailReq.current
    setPage('detail'); setCur(null)
    api('/api/downloads').then((d: Any) => { if (d && d.ok && reqId === detailReq.current) setDl(d) }).catch(() => {})
    setDetailSeason(season == null ? null : Number(season))
    const d = await api('/api/work?id=' + encodeURIComponent(id))
    if (reqId !== detailReq.current) return
    if (d && d.ok) {
      const w = d.work
      setCur(w)
      const nums = seasonNumListOf(w)
      const want = season == null ? null : Number(season)
      if (want != null && Number.isFinite(want) && want > 0 && (!nums.length || nums.includes(want))) {
        setDetailSeason(want)
      } else if (nums.length) {
        setDetailSeason(nums[0])
      } else {
        const explicit = Number(w && w.season_number)
        setDetailSeason(Number.isFinite(explicit) && explicit > 0 ? explicit : 1)
      }
    }
    setSkip({})
    if (!follow.some(f => String(f.id) === String(id))) return
    const sk = await api('/api/skip?id=' + encodeURIComponent(id))
    if (reqId !== detailReq.current) return
    if (sk && sk.ok) { const m: Any = {}; (sk.episodes || []).forEach((x: Any) => { m[x.season + '-' + x.ep] = x.segments || [] }); setSkip(m) } else setSkip({})
  }
  const seriesSiblingsOf = (w: Any): Any[] => {
    if (!w) return []
    const sid = String(w.series_id || '').trim()
    const seriesTitle = String(w.series_title || '').trim()
    if (!sid && !seriesTitle) return []
    const seasonNo = (x: Any) => Number(x && x.season_number) || 0
    return workLookup.filter((x: Any) => {
      if (String(x.id) === String(w.id)) return false
      const siblingSid = String(x.series_id || '').trim()
      if (sid) return siblingSid === sid
      return seriesTitle && String(x.series_title || '').trim() === seriesTitle
        && seasonNo(x) > 0 && seasonNo(w) > 0 && seasonNo(x) !== seasonNo(w)
    })
      .sort((a: Any, b: Any) => {
        const na = seasonNo(a), nb = seasonNo(b)
        if (na !== nb) return na - nb
        const ya = parseInt(a.year || '0', 10) || 0, yb = parseInt(b.year || '0', 10) || 0
        if (ya !== yb) return ya - yb
        return String(a.title || '').localeCompare(String(b.title || ''), 'zh-Hans-CN')
      })
  }
  const reloadWorkLocal = async (wid: string) => {
    const d = await api('/api/work?id=' + encodeURIComponent(wid))
    if (d && d.ok && d.work) {
      setCur((prev: Any) => (prev && String(prev.id) === String(wid) ? d.work : prev))
    }
  }
  const stopSrcPoll = () => {
    if (srcRefreshPoll.current) {
      clearInterval(srcRefreshPoll.current)
      srcRefreshPoll.current = null
    }
  }
  const startSrcPoll = (taskId: string) => {
    stopSrcPoll()
    if (!taskId) return
    srcRefreshPoll.current = setInterval(async () => {
      const r = await api('/api/work/sources/task?task_id=' + encodeURIComponent(taskId))
      if (taskId !== srcRefreshTaskId.current) return
      if (r && r.ok && r.task && srcTaskApplyRef.current) srcTaskApplyRef.current(r.task)
      else stopSrcPoll()
    }, 900)
  }
  const loadChannelOptions = async (wid?: string, season?: number | null, reset = false) => {
    const reqId = ++chReq.current
    setChannelLoading(true); setChannelError('')
    const qid = wid || (chTarget && chTarget.id) || ''
    let qsn = season != null ? Number(season) : (chSeason != null ? Number(chSeason) : 0)
    if (!Number.isFinite(qsn) || qsn <= 0) qsn = 0
    const params = new URLSearchParams()
    if (qid) params.set('id', qid)
    if (qsn) params.set('season', String(qsn))
    params.set('local', '1')
    const r = await api('/api/channels?' + params.toString())
    if (reqId !== chReq.current) return
    if (!r.ok || !Array.isArray(r.channels)) {
      setChannelError('无法加载追番渠道，请重试')
      setChannelOptions([])
    } else {
      const options = r.channels as Any[]
      setChannelOptions(options)
      const prevSel = reset ? [] : (chSel || []).filter((id: string) => options.some((x: Any) => x.id === id && x.available))
      const preferred = prevSel.length ? options.find((x: Any) => x.id === prevSel[0]) : bestFollowChannel(options)
      const selId = preferred ? preferred.id : ''
      setChSel(selId ? [selId] : [])
      const activeOpt = options.find((x: Any) => x.id === selId) || null
      const groups = (activeOpt && activeOpt.groups) || []
      if (reset || !chGroup || !groups.some((g: Any) => channelGroupKey(g) === chGroup)) {
        const recGroup = activeOpt ? bestChannelGroup(activeOpt) : null
        setChGroup(recGroup ? channelGroupKey(recGroup) : '')
      }
    }
    setChannelLoading(false)
  }
  const startSourceRefresh = async (wid: string, season?: number | null, session = srcRefreshSession.current) => {
    const body: Any = { id: wid }
    if (season != null && Number(season) > 0) body.season = Number(season)
    const r = await post('/api/work/sources/refresh', body)
    if (session !== srcRefreshSession.current) return
    if (r && r.ok) {
      if (r.task && srcTaskApplyRef.current) {
        srcRefreshTaskId.current = String(r.task.task_id || r.task.id || '')
        srcRefreshWorkId.current = String(r.task.work_id || wid)
        srcRefreshSeq.current = 0
        srcTaskApplyRef.current(r.task)
      }
      else if (r.task_id) {
        const t = await api('/api/work/sources/task?task_id=' + encodeURIComponent(String(r.task_id)))
        if (session !== srcRefreshSession.current) return
        if (t && t.ok && t.task && srcTaskApplyRef.current) {
          srcRefreshTaskId.current = String(t.task.task_id || t.task.id || r.task_id)
          srcRefreshWorkId.current = String(t.task.work_id || wid)
          srcRefreshSeq.current = 0
          srcTaskApplyRef.current(t.task)
        }
      }
      return
    }
    showBanner('刷新来源失败：' + ((r && r.error) || '请求失败'))
  }
  srcTaskApplyRef.current = (task: Any) => {
    if (!task) return
    const taskId = String(task.task_id || task.id || '')
    if (!taskId || taskId !== srcRefreshTaskId.current || String(task.work_id || '') !== srcRefreshWorkId.current) return
    const seq = Number(task.seq || 0)
    if (seq > 0 && seq <= srcRefreshSeq.current) return
    if (seq > 0) srcRefreshSeq.current = seq
    setSrcRefresh((prev: Any) => {
      if (prev && String(prev.task_id || prev.id || '') === taskId && !prev.running && task.running) return prev
      return task
    })
    const key = String(task.task_id || '') + ':' + String(task.status || '') + ':' + String(task.done || 0) + ':' + String(task.updated || 0)
    if (task.running) {
      if (!srcRefreshPoll.current) startSrcPoll(String(task.task_id || ''))
      return
    }
    stopSrcPoll()
    if (srcRefreshHandled.current === key) return
    srcRefreshHandled.current = key
    const wid = String(task.work_id || '')
    if (cur && String(cur.id) === wid) void reloadWorkLocal(wid)
    if (chOpen && chTarget && String(chTarget.id) === wid) {
      void loadChannelOptions(wid, chSeason, false)
    }
  }
  const openChannel = (w: Any, season?: number | null) => {
    const session = ++srcRefreshSession.current
    stopSrcPoll()
    srcRefreshTaskId.current = ''
    srcRefreshWorkId.current = String(w.id)
    srcRefreshSeq.current = 0
    srcRefreshHandled.current = ''
    setSrcRefresh(null)
    const rawSeason = season != null ? Number(season) : Number(currentSeasonOf(w, quarter))
    const sn = Number.isFinite(rawSeason) && rawSeason > 0 ? rawSeason : null
    setChTarget(w); setChSeason(sn); setChSel([]); setChGroup(''); setChannelOptions([]); setChannelError(''); setChFollowError('')
    setChStarted(false); setChOpen(true)
    setChLocalEpisodes([])
    void api('/api/work?id=' + encodeURIComponent(String(w.id))).then((r: Any) => {
      if (session === srcRefreshSession.current && r && r.ok && r.work) setChLocalEpisodes(downloadedEpisodes(r.work, sn))
    })
    void loadChannelOptions(w.id, sn, true)
    void startSourceRefresh(String(w.id), sn, session)
  }
  const closeChannelDialog = (open: boolean) => {
    setChOpen(open)
    if (!open) {
      srcRefreshSession.current += 1
      srcRefreshTaskId.current = ''
      srcRefreshWorkId.current = ''
      srcRefreshSeq.current = 0
      stopSrcPoll()
      setSrcRefresh(null)
      setChFollowError('')
    }
  }
  const startFollow = async () => {
    if (!chTarget) return
    setChFollowError('')
    const seasonSn = chSeason != null && chSeason > 0 ? chSeason : currentSeasonOf(chTarget, quarter)
    const activeChannel = channelOptions.find((x: Any) => x.id === (chSel && chSel[0]))
    const selectedGroup = ((activeChannel && activeChannel.groups) || [])
      .find((g: Any) => channelGroupKey(g) === chGroup) || null
    const groupName = selectedGroup ? channelGroupName(selectedGroup) : chGroup || ''
    const upName = selectedGroup ? String(selectedGroup.up || '') : ''
    const r0 = await post('/api/follow/start', {
      id: chTarget.id, name: chTarget.title, season: seasonSn, channels: chSel,
      group: groupName, up: upName, source: (chSel && chSel[0]) || '',
    })
    if (!r0 || !r0.ok) {
      setChFollowError('追番失败：' + ((r0 && r0.error) || '请求失败'))
      return
    }
    if (groupName && chSel[0]) {
      try { await post('/api/follow/source_pref', { id: chTarget.id, season: seasonSn,
        source: chSel[0], group: groupName, up: upName }) } catch (e) {}
    }
    const task = r0 && r0.source_refresh && r0.source_refresh.task ? r0.source_refresh.task : null
    if (task && task.running) {
      setChStarted(true)
      if (srcTaskApplyRef.current) srcTaskApplyRef.current(task)
    } else {
      closeChannelDialog(false)
      if (task && srcTaskApplyRef.current) srcTaskApplyRef.current(task)
    }
    void loadFollow()
    void refreshDownloads()
    const at = r0 && r0.assistant_task
    const thr = followHistoryThreshold(cfg)
    showBanner('已开始追番' + (!cfg?.video_target ? '，请选择视频存储目录后才能下载' : '') + '；默认只追新集（总集数<' + thr + '集时自动含历史），需要旧集可点「补全所有视频」' + (at ? '，并已通知小龙猫挑选最佳片源' : ''))
  }
  const downloadSeason = async (id: string, season: number) => {
    showBanner('正在检查第' + season + '季更新…')
    const r = await post('/api/follow/season_download', { id, season })
    if (r && r.ok) { showBanner('已触发检查第' + season + '季更新'); loadFollow(); try { const d = await api('/api/downloads'); if (d && d.ok) setDl(d) } catch (e) {} } else showBanner('下载失败：' + ((r && r.error) || ''))
  }
  const removeFollow = async (id: string) => { const r = await post('/api/follow/remove', { id }); await loadFollow(); showBanner(r && r.unfavorited ? '已移除追番，并取消 JF 收藏' : '已移除追番') }
  const goPage = (p: string, force = false) => {
    if (page === 'settings' && settingsDirty && p !== 'settings' && !force) {
      setConfirmDlg({ title: '有未保存的设置', desc: '当前修改还没保存，离开后会丢失。', okLabel: '放弃并离开', run: async () => { setSettingsDirty(false); goPage(p, true) } })
      return
    }
    const ORDER = ['home', 'follow', 'downloads', 'storage', 'settings']
    const fi = ORDER.indexOf(page), ti = ORDER.indexOf(p)
    setNavDir(fi >= 0 && ti >= 0 && fi !== ti ? (ti > fi ? 'left' : 'right') : 'fade')
    if (p !== page) { try { window.scrollTo(0, 0) } catch (e) {} }
    setPage(p)
    if (p === 'downloads') { refreshDownloadsPage() }
    if (p === 'help') loadAbout()
    if (p === 'home') loadRecs()
    if (p === 'storage') loadMounts()
    else setStorageTarget(null)
    if (p === 'logs') api('/api/state').then((d) => d.ok && setLogs(d.logs || []))
    if (p === 'follow') loadFollow()
    if (p === 'settings') { loadMounts(); loadJfUsers(); loadBili() }
  }
  const openStorageDir = async (dir: string) => {
    const parts = String(dir || '').split('/').filter(Boolean)
    if (!parts.length) { showBanner('视频目录无效'); return }
    let list = mounts
    if (!Array.isArray(list) || !list.length) {
      try {
        const d = await api('/api/mounts')
        if (d && d.ok) { list = d.mounts || []; setMounts(list) }
      } catch (e) {}
    }
    const seg0 = parts[0].trim()
    let mt = (list || []).find((m: Any) => String(m.name || '').trim() === seg0)
    if (!mt) mt = (list || []).find((m: Any) => String(m.name || '').trim().toLowerCase() === seg0.toLowerCase())
    if (!mt && seg0 === '115') mt = (list || []).find((m: Any) => m.type === '115')
    if (!mt && seg0 === '夸克') mt = (list || []).find((m: Any) => m.type === 'quark')
    if (!mt) { showBanner('找不到对应的存储挂载：' + seg0); return }
    setStorageTarget({ mid: mt.id, name: mt.name || '存储', segments: parts.slice(1) })
    goPage('storage')
  }
  const videoDirOf = (path: Any) => String(path || '').replace(/\/[^\/]+$/, '')
  const sourceWebUrl = (label: Any) => {
    const p0 = String(label || '').split('·')[0].trim()
    const low = p0.toLowerCase()
    const map: Record<string, string> = {
      mikan_cn: 'https://mikanani.me/', mikan: 'https://mikanani.me/',
      dmhy: 'https://www.dmhy.org/', acg_rip: 'https://acg.rip/',
      nyaa: 'https://nyaa.si/', bilibili: 'https://www.bilibili.com/',
    }
    if (map[low]) return map[low]
    const cid = p0.startsWith('src:') ? p0.slice(4) : p0
    const cs = ((cfg && cfg.sources && Array.isArray(cfg.sources.custom)) ? cfg.sources.custom : [])
      .find((x: Any) => String(x.id || '') === cid || String(x.name || '') === cid)
    return cs && cs.url ? String(cs.url).replace('{query}', '') : ''
  }
  const sourceLinkUrl = (label: Any, pageUrl?: Any) => {
    if (pageUrl) return String(pageUrl)
    const p0 = String(label || '').split('·')[0].trim().toLowerCase()
    if (p0 === 'bilibili') return ''
    return sourceWebUrl(label)
  }
  const startQR = async (kind: '115' | 'quark' | 'bili', app: string = 'web', after: any = null) => {
    setQr({ open: true, kind, img: '', msg: '获取二维码中…', poll: '', after })
    if (kind === '115') {
      const d = await post('/api/115/qr', { app: app || 'web' })
      if (!d.ok) { setQr((q: Any) => ({ ...q, msg: '失败：' + (d.error || '') })); return }
      setQr({ open: true, kind, uid: d.uid, img: d.qr_png,
        msg: '请用 115 App 扫码（固定网页端取码，扫码后按所选端绑定）',
        poll: '/api/115/qr/status?uid=' + encodeURIComponent(d.uid), okMsg: '115 登录成功', after })
    } else if (kind === 'quark') {
      const method = app === 'tv' ? 'tv' : 'web'
      const d = await post('/api/quark/qr', { method })
      if (!d.ok) { setQr((q: Any) => ({ ...q, msg: '失败：' + (d.error || '') })); return }
      const tv = method === 'tv' || d.mode === 'tv'
      setQr({ open: true, kind, img: d.qr_png,
        msg: tv ? '请用夸克 App 扫码（TV 端登录：仅浏览/播放，不支持离线下载）' : '请用夸克 App 扫码（网页版登录，用于离线下载）',
        poll: '/api/quark/qr/status?query_token=' + encodeURIComponent(d.query_token),
        okMsg: tv ? '夸克 TV 端登录成功' : '夸克登录成功', after })
    } else {
      const d = await post('/api/bili/qr', {})
      if (!d.ok) { setQr((q: Any) => ({ ...q, msg: '失败：' + (d.error || '') })); return }
      setQr({ open: true, kind, img: d.qr_png, msg: '请用哔哩哔哩 App 扫码', poll: '/api/bili/qr/status?key=' + encodeURIComponent(d.qrcode_key), okMsg: 'B 站登录成功', after })
    }
  }
  const testMount = async (m: Any) => {
    const r = await post('/api/mount/test', { id: m.id, type: m.type, cookies: m.cookies, access_token: m.access_token, url: m.url, username: m.username, password: m.password, root: m.root })
    if (r.ok) showBanner('连接正常' + (r.count !== undefined ? ' · ' + r.count + ' 项' : ''))
    else showBanner('连接失败：' + (r.error || ''))
  }
  const delMount = (m: Any) => setConfirmDlg({ title: '删除挂载？', desc: m.name + ' 的挂载会从列表移除（不影响网盘里的文件）。', okLabel: '删除', run: async () => { await post('/api/mount/remove', { id: m.id }); loadMounts(); showBanner('已删除挂载 ' + m.name) } })
  const addJfUser = async () => {
    if (!jfNewName.trim()) { setJfMsg('请输入用户名'); return }
    const r = await post('/api/jellyfin/users/create', { name: jfNewName.trim(), password: jfNewPass })
    setJfMsg(r.ok ? '已新建用户 ' + jfNewName : '失败：' + (r.error || ''))
    if (r.ok) { setJfNewName(''); setJfNewPass(''); loadJfUsers(); showBanner('已新建 媒体用户') }
  }
  const delJfUser = (u: Any) => setConfirmDlg({ title: '删除用户？', desc: '删除 媒体用户 ' + u.name + '。', okLabel: '删除', run: async () => { const r = await post('/api/jellyfin/users/delete', { id: u.id, name: u.name }); if (r.ok) { showBanner('已删除用户 ' + u.name); loadJfUsers() } else showBanner('失败：' + (r.error || '')) } })

  const toggleTheme = (e: Any) => {
    const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches
    const el = e && e.currentTarget ? e.currentTarget : null
    const r = el ? el.getBoundingClientRect() : null
    const next = theme === 'dark' ? 'light' : 'dark'
    let played = false
    try {
      if (!reduce) played = sweepPage({ at: r ? { x: r.left + r.width / 2, y: r.top + r.height / 2 } : { x: window.innerWidth / 2, y: window.innerHeight / 2 }, keep: el || undefined, work: new Promise((res) => setTimeout(res, 240)), change: () => setTheme(next) })
    } catch (err) { played = false }
    if (!played) setTheme(next)
  }

  const tabs = [
    { value: 'home', label: '首页', icon: I.home },
    { value: 'follow', label: '追番', icon: I.follow },
    { value: 'downloads', label: '下载', icon: I.downloads },
    { value: 'storage', label: '存储', icon: I.storage },
    { value: 'settings', label: '设置', icon: I.settings },
  ]
  const hero = heroPool[heroIdx] || null


  const [searchOpen, setSearchOpen] = useState(false)
  const [searchQ, setSearchQ] = useState('')
  const [histOpen, setHistOpen] = useState<Record<string, boolean>>({})
  const searchScope = (page === 'home' || page === 'detail') ? 'library' : (['follow', 'downloads', 'storage', 'settings'].includes(page) ? page : 'library')
  useEffect(() => {
    if (!searchOpen || searchScope !== 'library' || !libraryPartial || searchIndex.length) return
    void loadSearchIndex()
  }, [searchOpen, searchScope, libraryPartial, searchIndex.length])
  const libraryIndex = useMemo(() => {
    const idx = new Map<string, Any>()
    const source = searchIndex.length ? searchIndex : works
    for (const w of source) {
      const title = String(w.title || '')
      let py = '', init = ''
      try { py = pinyinFull(title); init = pinyinInitials(title) } catch (e) {}
      idx.set(String(w.id), {
        title: normSearch(title),
        py, init,
        hay: normSearch([title, w.year, quarterOf(w), shortQuarter(quarterOf(w)), quarterLabel(quarterOf(w)), (w.genres || []).join(' '), w.tmdb, w.imdb].join(' ')),
        plot: normSearch(w.plot || ''),
      })
    }
    return idx
  }, [works, searchIndex])
  const historyGroups = useMemo(() => {
    const map = new Map<string, Any>()
    const workById = new Map<string, Any>()
    for (const w of workLookup) workById.set(String(w.id), w)
    const dlRows: Any[] = []
    const seen = new Set<string>()
    const taskByKey = new Map<string, Any>()
    for (const t of ((dl && dl.tasks) || []) as Any[]) {
      if (t.work && t.ep) taskByKey.set(String(t.work) + ':' + String(t.season || 1) + ':' + String(t.ep), t)
    }
    for (const h of ((dl && dl.history) || []) as Any[]) {
      const key = h.work && h.ep ? String(h.work) + ':' + String(h.season || 1) + ':' + String(h.ep) : ''
      const tk = key ? taskByKey.get(key) : null
      const hStatus = String(h.status || '')
      const taskLive = !!tk && !['done', 'failed', 'cancelled', 'canceled'].includes(String(tk.status || ''))
      // 旧失败历史不应遮挡正在自动重试的新任务；任务成功后会原地合并为 done。
      const showTask = !!tk && (!['done', 'failed'].includes(hStatus) || (hStatus === 'failed' && taskLive))
      let row = h
      if (tk && showTask) {
        const prog = tk.progress != null ? (tk.progress + '%') : ''
        const stateText = tk.error ? ('失败：' + String(tk.error)) : (tk.progress_text || tk.status_text || ((tk.cloud_destination || tk.quark_destination ? '下载中 ' : (tk.downloader_id ? '懒猫下载器 ' : '已找到片源，准备下载 ')) + prog))
        const displayStatus = hStatus === 'failed' ? (taskLive ? 'queued' : hStatus) : hStatus
        row = { ...h, ...tk, work: h.work, season: h.season, ep: h.ep, status: displayStatus, _task: ['queued', 'searching'].includes(displayStatus) ? 'queued' : displayStatus,
          state: stateText, warning: tk.warning || '', accel_message: tk.accel_message || '', error: tk.error || '', at: h.at || tk.at || tk.added || 0 }
      }
      dlRows.push(row)
      if (key) seen.add(key)
    }
    for (const t of ((dl && dl.tasks) || []) as Any[]) {
      const key = t.work && t.ep ? String(t.work) + ':' + String(t.season || 1) + ':' + String(t.ep) : ''
      if (key && seen.has(key)) continue
      const at = Number(t.at || t.started_at || t.added || 0)
      const prog = t.progress != null ? (t.progress + '%') : ''
      const stateText = t.error ? ('失败：' + String(t.error)) : (t.progress_text || t.status_text || ((t.cloud_destination || t.quark_destination ? '下载中 ' : t.downloader_id ? '懒猫下载器 ' : '排队中 ') + prog))
      dlRows.push({ ...t, _task: true, status: t.error ? 'failed' : '',
        at, state: stateText, warning: '', accel_message: t.accel_message || '', error: t.error || '' })
    }
    dlRows.sort((a: Any, b: Any) => Number(b.at || 0) - Number(a.at || 0))
    for (const h of dlRows) {
      const wid = String(h.work || '')
      const w = wid ? workById.get(wid) : null
      const libName = String((w && w.library) || h.library || '')
      const seasonHint = (h.season != null && h.season !== '') ? Number(h.season) : Number(h.season_number || 0)
      const isoMovie = libName === '电影' || Number(h.season || 0) === 0
      const msn = Number(seasonHint || (isoMovie ? 0 : 1)) || 1
      const raw = String(h.work_name || h.title || h.name || '未知作品')
      const baseTitle0 = (w && w.title) || h.work_name || h.series_title || raw.replace(/^\[[^\]]+\]\s*/, '').replace(/\s+-\s+S\d+E\d+.*$/i, '')
      const baseTitle = String(baseTitle0).replace(/\s*第\s*[0-9一二三四五六七八九十]+\s*季\s*$/, '').trim()
      const explicitSn = Number((w && w.season_number) || h.season_number) || 0
      const flatTitle = String(baseTitle0 || '').replace(/\s*[（(]\d{4}[)）]\s*$/, '').trim()
      const hasSeasonMarker = /第\s*[0-9一二三四五六七八九十]+\s*[季期]|Season\s*\d+|(?:^|[\s._-])S\d+/i.test(flatTitle)
      const effectiveSn = isoMovie ? 0 : (explicitSn > 0 ? explicitSn : msn)
      let title = isoMovie ? baseTitle : (baseTitle + ' ' + seasonBadgeText(effectiveSn))
      const hasExplicitSeries = !!(w && w.series_id) || !!(h.series_id) || explicitSn > 0
      if (!isoMovie && explicitSn > 0 && hasExplicitSeries) {
        if (hasSeasonMarker || explicitSn <= 1) title = flatTitle
        else title = flatTitle + ' ' + seasonBadgeText(explicitSn)
      }
      const sid = String((w && w.series_id) || h.series_id || '').trim()
      const ownerKey = sid && !isoMovie ? ('series:' + sid) : (wid ? ('work:' + wid) : ('title:' + normSearch(title)))
      const key = String(h.group_key || (ownerKey + ':S' + effectiveSn))
      if (!map.has(key)) map.set(key, { key, ownerKey, title, items: [] as Any[], latest: 0, latestItem: null as Any })
      const g = map.get(key)
      g.items.push(h)
      const at = Number(h.at || 0)
      if (at >= g.latest) { g.latest = at; g.latestItem = h }
    }
    return Array.from(map.values()).sort((a, b) => (b.latest || 0) - (a.latest || 0))
  }, [dl, workLookup])
  const searchResults = useMemo(() => {
    const q = normSearch(searchQ)
    if (!q) return []
    if (searchScope === 'library') {
      const rows: [number, Any][] = []
      const source = searchIndex.length ? searchIndex : displayWorks
      for (const w of source) {
        const ix = libraryIndex.get(String(w.id))
        if (!ix) continue
        let score = 0
        if (ix.title === q) score = 1300
        else if (ix.title.startsWith(q)) score = 1100
        else if (ix.title.includes(q)) score = 950
        else if (ix.py.includes(q)) score = 850
        else if (ix.init.includes(q)) score = 800
        else if (approxIncludes(ix.title, q)) score = 680
        else if (ix.hay.includes(q)) score = 560
        else if (ix.plot.includes(q)) score = 420
        if (!score) continue
        score += Math.min(80, (parseFloat(w.rating) || 0) * 6) + (ix.title === q ? 40 : 0)
        rows.push([score, w])
      }
      rows.sort((a, b) => b[0] - a[0] || String(b[1].year || '').localeCompare(String(a[1].year || '')))
      return rows.slice(0, 100).map((x) => x[1])
    }
    if (searchScope === 'follow') return follow.filter((f: Any) => {
      const w = workLookup.find((x) => String(x.id) === String(f.id)) || {}
      const s = normSearch((f.name || w.title || '') + ' ' + (f.channels || []).join(' '))
      return textMatchScore(s, normSearch(q)) > 0 || approxIncludes(s, normSearch(q))
    }).slice(0, 100)
    if (searchScope === 'downloads') {
      const rows = [...(dl.tasks || []).map((t: Any) => ({ ...t, _kind: '任务' })), ...(dl.history || []).map((h: Any) => ({ ...h, _kind: '历史' }))]
      return rows.filter((r: Any) => {
        const s = normSearch(JSON.stringify(r))
        return s.includes(normSearch(searchQ)) || approxIncludes(s, normSearch(searchQ))
      }).slice(0, 100)
    }
    if (searchScope === 'storage') return mounts.filter((m: Any) => {
      const s = normSearch((m.name || '') + ' ' + (m.type || '') + ' ' + (m.root || ''))
      return s.includes(normSearch(searchQ)) || approxIncludes(s, normSearch(searchQ))
    })
    if (searchScope === 'settings') return SETTINGS_INDEX.filter((x) => textMatchScore(x.label + ' ' + x.keys, normSearch(searchQ)) > 0)
    return []
  }, [searchQ, searchScope, works, displayWorks, workLookup, searchIndex, follow, dl, mounts, libraryIndex])
  const [ctx, setCtx] = useState<Any>(null)
  const ctxRef = useRef<Any>(null)
  const lpRef = useRef<Any>(null)
  const openCtx = (x: number, y: number, w: Any) => {
    const vw = window.innerWidth || 390, vh = window.innerHeight || 844
    const o = { x: Math.max(8, Math.min(x, vw - 186)), y: Math.max(8, Math.min(y, vh - 158)), w }
    ctxRef.current = o
    setCtx(o)
  }
  const closeCtx = () => { ctxRef.current = null; setCtx(null) }
  const ctxHandlers = (w: Any) => ({
    onContextMenu: (e: Any) => { e.preventDefault(); e.stopPropagation(); openCtx(e.clientX, e.clientY, w) },
    onTouchStart: (e: Any) => {
      const t = e.touches[0]
      clearTimeout(lpRef.current)
      lpRef.current = setTimeout(() => { lpRef.current = null; openCtx(t.clientX, t.clientY, w) }, 500)
    },
    onTouchMove: () => { clearTimeout(lpRef.current) },
    onTouchEnd: () => { clearTimeout(lpRef.current) },
    onTouchCancel: () => { clearTimeout(lpRef.current) },
  })

  const homeLoading = !libraryLoaded || !startupReady || (libraryScanning && works.length === 0)
  const imageCacheTotal = Number(imageCacheSummary ? imageCacheSummary.count : (imageCache.total ?? imageCache.count ?? 0)) || 0
  const homeIsCurrent = !!quarter && quarter === (currentQuarter || quarterForDate())
  const homeWeekdayGroups = useMemo(() => {
    if (!homeIsCurrent) return []
    const arr = list.map((w) => {
      const wd = w.weekdays && typeof w.weekdays[quarter as string] === 'number' ? Number(w.weekdays[quarter as string]) : null
      return { w, weekday: wd }
    })
    return ['周一', '周二', '周三', '周四', '周五', '周六', '周日', '未定'].map((label, idx) => ({
      label,
      items: arr.filter((x) => (x.weekday == null ? 7 : x.weekday) === idx),
    })).filter((g) => g.items.length)
  }, [homeIsCurrent, list, quarter])
  const displayTitle = (t: Any): string => String(t || '').replace(/\s*[（(]\d{4}[)）]\s*$/, '').trim()
  const seasonDisplayTitle = (w: Any, base?: Any): string => {
    const baseText = displayTitle(base || (w && w.title) || '')
    if (baseText) return baseText
    return seasonBadgeText(Number((w && w.season_number) || 0))
  }
  const cleanEpisodeName = (raw: Any, workTitle: string): string => {
    const t = String(raw || '').trim()
    if (!t) return ''
    const m = t.match(/^(.*?)\s*[-–—]\s*S\d{1,2}E\d{1,3}$/i)
    if (m) {
      const base0 = String(m[1] || '').trim()
      if (!base0) return ''
      const norm = (x: string) => x.replace(/\s+/g, '').toLowerCase()
      if (norm(base0) === norm(workTitle) || norm(workTitle).includes(norm(base0)) || norm(base0).includes(norm(workTitle))) return ''
      return base0
    }
    return t
  }
  const titleForQuarter = (w: Any): string => {
    const sm = seasonMetaOf(w, seasonForQuarter(w, quarter))
    return displayTitle((sm && sm.title) || (w && w.title) || '')
  }
  const curSeasonList: Any[] = (cur && Array.isArray(cur.seasons)) ? cur.seasons : []
  const curSeasonSorted: Any[] = [...curSeasonList].sort((a: Any, b: Any) => (Number(a.season) || 0) - (Number(b.season) || 0))
  const curSeasonNumsSorted = curSeasonSorted.map((s: Any) => Number(s.season)).filter((n: number) => Number.isFinite(n) && n > 0)
  const wantedDetailSn = detailSeason != null ? Number(detailSeason) : null
  const detailSn = curSeasonNumsSorted.length
    ? (wantedDetailSn != null && curSeasonNumsSorted.includes(wantedDetailSn) ? wantedDetailSn : curSeasonNumsSorted[0])
    : (wantedDetailSn != null && Number.isFinite(wantedDetailSn) && wantedDetailSn > 0
      ? wantedDetailSn
      : (Number(cur && cur.season_number) > 0 ? Number(cur.season_number) : 1))
  useEffect(() => {
    if (!srcOpen || !cur || !cur.id) return
    void startSourceRefresh(String(cur.id), detailSn)
  }, [srcOpen, cur && cur.id, detailSn])
  const detailSeasonObj = curSeasonSorted.find((x: Any) => Number(x.season) === Number(detailSn)) || curSeasonSorted[0] || null
  const detailMeta = seasonMetaOf(cur, detailSn)
  const detailTitle = seasonDisplayTitle(cur, (detailMeta && detailMeta.title) || (cur && cur.title) || '')
  const detailFollowed = !!(cur && follow.some((f: Any) => String(f.id) === String(cur.id)))
  const curSeasonNums = new Set(curSeasonList.length > 1 ? curSeasonList.map((s: Any) => Number(s.season) || 1) : [])
  const detailSeriesSiblings: Any[] = cur
    ? seriesSiblingsOf(cur).filter((x: Any) => {
        const sn = Number(x.season_number) || 0
        return !(sn && curSeasonNums.has(sn))
      }).sort((a: Any, b: Any) => {
        const sa = Number(a.season_number) || 0, sb = Number(b.season_number) || 0
        if (sa !== sb) return sa - sb
        const ya = Number(a.year) || 0, yb = Number(b.year) || 0
        if (ya !== yb) return ya - yb
        return String(a.title || '').localeCompare(String(b.title || ''), 'zh-Hans-CN')
      })
    : []
  const canSwitchDetailSeason = !!(cur && (curSeasonList.length > 1 || detailSeriesSiblings.length > 0))
  const detailSeasonOptions: Any[] = cur ? [
    ...curSeasonSorted.map((s: Any) => {
      const singleExplicit = curSeasonSorted.length === 1 && Number(cur.season_number) > 0
      return {
        value: 'c:' + cur.id + ':' + s.season,
        label: singleExplicit ? seasonDisplayTitle(cur) : seasonDisplayTitle(cur, (seasonMetaOf(cur, Number(s.season))?.title) || ('第' + s.season + '季')),
      }
    }),
    ...detailSeriesSiblings.map((x: Any) => ({ value: 'w:' + x.id, label: seasonDisplayTitle(x) })),
  ] : []
  const detailSeasonValue = cur ? ('c:' + cur.id + ':' + (detailSn || 1)) : ''
  const detailSeasonLabel = seasonDisplayTitle(cur, ((detailSeasonOptions.find((o: Any) => o.value === detailSeasonValue) || detailSeasonOptions[0] || {}).label) || detailTitle)
  const detailPlot = (detailMeta && detailMeta.overview) || (cur && cur.plot) || ''
  const detailEpCount = detailSeasonObj
    ? ((detailSeasonObj.episodes || detailSeasonObj.eps || []) as Any[]).length
    : (cur && cur.episodes) || 0
  const renderWorkCard = (w: Any) => {
    const sqSn = seasonForQuarter(w, quarter)
    const sqMeta = seasonMetaOf(w, sqSn)
    const cardTitle = displayTitle(w.title || '')
    const cardEps = workEpisodeCount(w, sqSn ? [sqSn] : undefined)
    const badgeSn = Number(w.season_number) > 0 ? Number(w.season_number) : Number(sqSn) || 0
    const seasonTag = w.library === '电影' ? '' : (badgeSn > 1 ? seasonBadgeText(badgeSn) : '')
    return (
    <Panel key={w.id} className="card-lift relative cursor-pointer overflow-hidden !rounded-[18px] p-0 active:scale-[0.98]" {...ctxHandlers(w)} onClick={() => { if (ctxRef.current) { closeCtx(); return } openDetail(w.id, sqSn) }}>
      <div className="relative aspect-[2/3] w-full overflow-hidden bg-white/5">
        <PosterArt w={w} title={cardTitle} />
        {seasonTag && (
          <span className="absolute left-1.5 top-1.5 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-white shadow-sm backdrop-blur-sm">{seasonTag}</span>
        )}
          {parseFloat(((sqMeta && sqMeta.rating) || w.rating)) > 0 && (
          <span className="absolute right-1.5 top-1.5 rounded-full bg-black/60 px-1.5 py-0.5 text-[11px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">
            {'★ ' + ((sqMeta && sqMeta.rating) || w.rating)}
          </span>
        )}
        {cardEps > 0 && (
          <span className="absolute bottom-1.5 right-1.5 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">{cardEps} 集</span>
        )}
      </div>
      <div className="px-2 py-1">
        <div className="truncate text-[13px] font-semibold leading-snug tracking-[-0.01em]">{cardTitle}</div>
      </div>
    </Panel>
  ) }

  return (
    <div
      className="min-h-screen w-full overflow-x-clip"
      onTouchStart={(e: Any) => {
        if (e.touches.length !== 1 || (window.scrollY || 0) > 0) { pageTouch.current.dragging = false; return }
        const t = e.touches[0]
        pageTouch.current = { sx: t.clientX, sy: t.clientY, dragging: true, axis: '', moved: false }
      }}
      onTouchMove={(e: Any) => {
        const h = pageTouch.current
        if (!h.dragging) return
        const t = e.touches[0]
        const dx = t.clientX - h.sx, dy = t.clientY - h.sy
        if (!h.axis && (Math.abs(dx) > 8 || Math.abs(dy) > 8)) h.axis = Math.abs(dx) > Math.abs(dy) ? 'x' : 'y'
        if (h.axis === 'y' && dy > 0 && (window.scrollY || 0) <= 0) {
          const v = Math.min(dy * 0.55, 160)
          pagePullRef.current = v
          setPagePull(v)
        }
      }}
      onTouchEnd={() => {
        pageTouch.current.dragging = false
        pageTouch.current.axis = ''
        if (pagePullRef.current > 0) { pagePullRef.current = 0; setPagePull(0) }
      }}
      onTouchCancel={() => { pageTouch.current.dragging = false; pageTouch.current.axis = ''; pagePullRef.current = 0; setPagePull(0) }}
    >
      <GlassToaster />
      <Onboarding open={onboardingOpen} onClose={() => setOnboardingOpen(false)}
        onNavigate={(destination) => goPage(destination)}
        onConfigSaved={(next) => setCfg(next)} />
      {(newVer || banner) && (
        <div className="fixed left-1/2 top-[calc(64px+env(safe-area-inset-top,0px))] z-50 -translate-x-1/2">
          {banner ? (
            <Btn size="sm" material="tinted" className="h-auto min-h-9 max-w-[calc(100vw-2rem)] !whitespace-normal break-words py-2 text-center leading-5 bg-[var(--accent)] text-white shadow-lg" onClick={() => setBanner('')}>
              {banner}
            </Btn>
          ) : (
            <Btn size="sm" material="tinted" className="bg-[var(--accent)] text-white shadow-lg" onClick={refreshVersion}>
              发现新版本，点此刷新 ↻
            </Btn>
          )}
        </div>
      )}
      <header className="fixed inset-x-0 top-0 z-40" style={{ paddingTop: 'env(safe-area-inset-top, 0px)', display: searchOpen ? 'none' : undefined }}>
        <div className="mx-auto grid h-[56px] w-full max-w-[1080px] grid-cols-[1fr_auto_1fr] items-center gap-2 px-4">
          <div className="flex items-center gap-1.5 justify-self-start">
            <button className="gbtn inline-flex size-11 shrink-0 items-center justify-center rounded-full [&_svg]:size-[18px]" aria-label="搜索" onClick={() => { setSearchQ(''); setSearchOpen(true) }}>
              {I.search}
            </button>
            {page === 'home' && (
              <span className="relative inline-flex size-11 shrink-0 items-center justify-center">
                <span className="gbtn inline-flex size-11 items-center justify-center rounded-full [&_svg]:size-[18px]" aria-hidden="true">{I.sort}</span>
                <select
                  aria-label="排序"
                  title="排序"
                  value={sortBy}
                  onChange={(e) => setSortBy(e.target.value)}
                  className="absolute inset-0 z-10 size-full cursor-pointer appearance-none opacity-0"
                >
                  <option value="updated">最近更新</option>
                  <option value="rating">评分最高</option>
                  <option value="rating_asc">评分最低</option>
                  <option value="title">名称 A–Z</option>
                  <option value="title_desc">名称 Z–A</option>
                  <option value="episodes">集数最多</option>
                </select>
              </span>
            )}
          </div>
          <div className="flex items-center justify-center">
            {page === 'home' && (
              <span className="relative inline-flex items-center">
                <select
                  aria-label="季度"
                  value={quarter}
                  onChange={(e) => setQuarter(e.target.value)}
                  className="gbtn h-11 max-w-[112px] appearance-none rounded-full pr-8 pl-3 text-[13px] font-semibold outline-none"
                >
                  {quarters.map((q) => (
                    <option key={q} value={q}>{shortQuarter(q)} · {(quarterCounts && quarterCounts[q] != null ? Number(quarterCounts[q]) : displayWorks.filter((w: Any) => inQuarter(w, q)).length)} 部</option>
                  ))}
                </select>
                <svg viewBox="0 0 24 24" className="pointer-events-none absolute right-2.5 size-[15px] opacity-80" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M6 9l6 6 6-6" /></svg>
              </span>
            )}
            {page === 'follow' && (
              <button type="button" disabled={!follow.length}
                className="gbtn h-11 shrink-0 rounded-full px-4 text-[13px] font-semibold disabled:opacity-45"
                onClick={() => post('/api/engine/run', {}).then(() => { showBanner('已触发检查更新'); setTimeout(() => api('/api/downloads').then((d) => d.ok && setDl(d)), 1200) })}>
                检查更新
              </button>
            )}
            {page === 'detail' && cur && (
              <>
              <div className="relative">
                <button type="button" aria-expanded={detailMenuOpen}
                  className="gbtn h-11 shrink-0 rounded-full px-4 text-[13px] font-semibold"
                  onClick={() => setDetailMenuOpen((v) => !v)}>管理 ▾</button>
                {detailMenuOpen && (
                  <>
                    <div className="fixed inset-0 z-40" onClick={() => setDetailMenuOpen(false)} />
                    <div className="absolute left-1/2 top-full z-50 mt-1 max-h-[70vh] w-60 -translate-x-1/2 overflow-y-auto rounded-2xl border border-[color:var(--hairline)] bg-[color:var(--surface)] p-1.5 text-sm shadow-[0_12px_32px_rgba(0,0,0,.22)]">
                      {(() => {
                        const isFollowed = follow.some(f => String(f.id) === String(cur.id))
                        const dsn0 = Number(detailSn || 1)
                        const so0 = (cur.seasons || []).find((x: Any) => Number(x.season) === dsn0) || detailSeasonObj || null
                        const act = (fn: () => void) => () => { setDetailMenuOpen(false); fn() }
                        const itemCls = 'block w-full rounded-xl px-3 py-2 text-left text-sm hover:bg-current/[0.06]'
                        return <>
                          {so0 && cur.library !== '电影' && <button className={itemCls} onClick={act(() => downloadSeason(cur.id, dsn0))}>检查更新</button>}
                          {so0 && cur.library !== '电影' && <button className={itemCls} onClick={act(async () => { showBanner('正在核对本季视频文件…'); const r = await post('/api/work/complete_season', { id: cur.id, season: dsn0 }); showBanner(r.ok ? ('已检查本季：现有 ' + (r.exist || 0) + ' 集，已排队下载 ' + (r.queued || 0) + ' 集' + (r.pending ? ('；来源刷新中，刷新后自动加入 ' + r.pending + ' 集') : '') + (r.errors && r.errors.length ? ('；部分失败：' + r.errors.join(', ')) : '')) : ('补全本季视频失败：' + (r.error || ''))); try { const d = await api('/api/downloads'); if (d && d.ok) setDl(d) } catch (e) {} })}>补全本季视频</button>}
                          {isFollowed && <button className={itemCls} onClick={act(scanSegments)}>扫描片头片尾</button>}
                          <button className={itemCls} onClick={act(() => setCommunityWork({ ...cur, contributionTarget: { kind: 'work', label: '作品详情' }, communityMode: 'issue' }))}>纠错</button>
                          <button className={itemCls} onClick={act(() => setCommunityWork({ ...cur, contributionTarget: { kind: 'work', label: '作品资料' }, communityMode: 'pr' }))}>贡献元数据</button>
                        </>
                      })()}
                    </div>
                  </>
                )}
              </div>
              </>
            )}
          </div>
          <div className="flex items-center gap-1.5 justify-self-end">
            <button className="gbtn relative inline-flex size-11 items-center justify-center rounded-full [&_svg]:size-[18px]" aria-label="通知" onClick={() => setNoteOpen((v) => !v)}>
              {I.bell}
              {unread > 0 && <span className="absolute right-2.5 top-2.5 size-2 rounded-full bg-red-500" />}
            </button>
            <button className="gbtn inline-flex size-11 items-center justify-center rounded-full [&_svg]:!size-[19px]" aria-label="切换主题" onClick={toggleTheme}>
              {I.theme}
            </button>
          </div>
        </div>
        {noteOpen && (
          <>
            <div className="fixed inset-0 z-40" onClick={() => setNoteOpen(false)} />
            <div className="absolute right-4 top-[calc(56px+env(safe-area-inset-top,0px))] z-50 w-80 max-w-[calc(100vw-2rem)] rounded-[22px] border border-[color:var(--hairline)] bg-[color:var(--surface)] p-3 text-[color:var(--fg)] shadow-[0_10px_30px_rgba(0,0,0,.14)]">
              <div className="mb-2 flex items-center justify-between px-1">
                <span className="text-[15px] font-semibold">通知</span>
                <div className="flex items-center">
                  <button className="rounded-full px-2 py-1 text-xs text-[color:var(--text-3)] hover:bg-black/5" onClick={async () => { await post('/api/notifications/read', { all: true }); loadNotes() }}>全部已读</button>
                  <button className="rounded-full px-2 py-1 text-xs" aria-label="关闭通知" onClick={() => setNoteOpen(false)}>关闭</button>
                </div>
              </div>
              <div className="max-h-72 overflow-auto">
                {notes.length === 0 && <div className="py-6 text-center text-xs text-[color:var(--text-3)]">暂无通知</div>}
                {notes.slice(0, 20).map((n: Any) => (
                  <div key={n.id} className="flex items-start gap-2 border-b border-[color:var(--hairline)] py-2 text-xs last:border-b-0">
                    <div className="min-w-0 flex-1">
                      <div className="font-medium">{n.title}</div>
                      <div className="text-[color:var(--text-3)]">{n.body}</div>
                      <div className="mt-0.5 text-[10px] text-[color:var(--text-3)]">{notificationTime(n.ts)}</div>
                    </div>
                    {!n.read && <button className="shrink-0 rounded-full bg-black/[0.06] px-2 py-1 text-[10px] dark:bg-white/10" onClick={async () => { await post('/api/notifications/read', { id: n.id }); loadNotes() }}>已读</button>}
                  </div>
                ))}
              </div>
            </div>
          </>
        )}
      </header>

      <main
        className={"mx-auto w-full overflow-x-clip px-4 pb-[calc(128px+env(safe-area-inset-bottom,0px))] md:px-6 " + (page === 'home' ? 'max-w-[1600px] pt-0' : 'max-w-[1080px] pt-[calc(68px+env(safe-area-inset-top,0px))]')}
      >
        <div key={page} className={'page-anim page-anim-' + navDir}>
        {page === 'detail' && !cur && <DetailLoadingSkeleton />}
        {page === 'home' && (
          <>
            {hero && (
              <div
                className="relative left-1/2 mb-4 w-screen -translate-x-1/2 touch-pan-y overflow-hidden md:mb-6 [--heroH:min(46vh,400px)] md:[--heroH:520px]"
                style={{
                  height: 'calc(var(--heroH) + env(safe-area-inset-top, 0px) + ' + pagePull.toFixed(1) + 'px)',
                  transition: pagePull ? 'none' : 'height .5s cubic-bezier(.23,1,.32,1)',
                }}
                onPointerEnter={() => setHeroPaused(true)} onPointerLeave={() => setHeroPaused(false)} onFocus={() => setHeroPaused(true)} onBlur={() => setHeroPaused(false)}
                onTouchStart={(e: Any) => { if (e.touches.length !== 1) return; const t = e.touches[0]; heroTouch.current = { sx: t.clientX, sy: t.clientY, dragging: true, axis: '', moved: false } }}
                onTouchMove={(e: Any) => {
                  const h = heroTouch.current
                  if (!h.dragging) return
                  const t = e.touches[0]
                  const dx = t.clientX - h.sx, dy = t.clientY - h.sy
                  if (!h.axis && (Math.abs(dx) > 8 || Math.abs(dy) > 8)) h.axis = Math.abs(dx) > Math.abs(dy) ? 'x' : 'y'
                  if (h.axis === 'x') { h.moved = true; setHeroDx(dx) }
                }}
                onTouchEnd={() => {
                  const h = heroTouch.current
                  if (!h.dragging) return
                  h.dragging = false
                  if (h.axis === 'x') {
                    const dx = heroDx
                    const n = heroPool.length
                    if (n > 1 && dx < -40) setHeroIdx((i) => (i + 1) % n)
                    else if (n > 1 && dx > 40) setHeroIdx((i) => (i - 1 + n) % n)
                    setHeroDx(0)
                  }
                  h.axis = ''
                  setTimeout(() => { h.moved = false }, 260)
                }}
                onTouchCancel={() => { const h = heroTouch.current; h.dragging = false; h.axis = ''; setHeroDx(0); setHeroPull(0); setTimeout(() => { h.moved = false }, 260) }}
              >
                <div
                  className="flex h-full w-full will-change-transform"
                  style={{
                    transform: 'translateX(calc(' + (-heroIdx * 100) + '% + ' + heroDx.toFixed(1) + 'px))',
                    transition: heroDx ? 'none' : 'transform .55s cubic-bezier(.22,.8,.2,1)',
                  }}
                >
                  {heroPool.map((h, i) => (
                    <div
                      key={h.id + '-' + i}
                      className="relative h-full w-full shrink-0 cursor-pointer"
                      onClick={(e) => { if (heroTouch.current.moved) { e.preventDefault(); return } if (h._rec) { setRecView({ rec: h._rec, work: h }); return } openDetail(h.id, seasonForQuarter(h, quarter)) }}
                    >
                      <PosterArt w={h} title={h._rec ? displayTitle(h.title) : titleForQuarter(h)}
                        imgClass="absolute inset-0 size-full object-cover" style={{ objectPosition: 'center 22%' }}
                        fallbackClass="absolute inset-0 bg-white/10 text-[96px] text-white/50" draggable={false} loading={i === heroIdx ? 'eager' : 'lazy'} />
                      <div className="absolute inset-0" style={{ background: 'linear-gradient(180deg, rgba(0,0,0,0) 30%, rgba(0,0,0,.55) 62%, rgba(0,0,0,.86) 100%)' }} />
                      <div className="absolute inset-x-0 bottom-[56px] flex flex-col items-center gap-2 px-4 text-center">
                        {h._rec && (
                          <span className="inline-flex items-center gap-1.5 rounded-full bg-black/60 px-3 py-1 text-[11px] font-semibold text-white shadow-sm backdrop-blur-sm">
                            来自小龙猫推荐<span className="font-normal text-white/70">· 点击查看推荐理由</span>
                          </span>
                        )}
                        <h1 className="text-balance text-[clamp(22px,5vw,34px)] leading-tight font-bold tracking-[-0.02em] text-white [text-shadow:0_2px_12px_rgba(0,0,0,.55)]">{h._rec ? displayTitle(h.title) : titleForQuarter(h)}</h1>
                        <div className="flex items-center gap-2">
                          {parseFloat(h.rating) > 0 && <span className="text-xs font-medium tabular-nums text-white/90">{'★ ' + h.rating}</span>}
                          <span className="text-xs text-white/90 drop-shadow">{h.year}</span>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
                <div className="absolute inset-x-0 bottom-1 flex justify-center gap-1.5">
                  {heroPool.map((_, i) => (
                    <button key={i} aria-label={'第 ' + (i + 1) + ' 张'} className="flex h-9 w-7 items-center justify-center" onClick={(e) => { e.stopPropagation(); setHeroDx(0); setHeroIdx(i) }}>
                      <span className="block h-2 rounded-full transition-all" style={{ width: i === heroIdx ? 18 : 8, background: i === heroIdx ? '#fff' : 'rgba(255,255,255,.45)' }} />
                    </button>
                  ))}
                </div>
              </div>
            )}
            {homeLoading && list.length === 0 && recWorks.length === 0 && (
              <HomeLoadingSkeleton />
            )}
            {!homeLoading && list.length === 0 && recWorks.length === 0 && (
              <div className="flex min-h-[68vh] items-center justify-center px-4">
                <Panel className="w-full max-w-md p-8 text-center text-sm text-[color:var(--text-3)]">还没有番剧。请检查元数据是否已完成同步。</Panel>
              </div>
            )}
            {homeIsCurrent && homeWeekdayGroups.length ? (
              <div className="flex flex-col gap-4">
                {homeWeekdayGroups.map((g) => (
                  <section key={g.label}>
                    <div className="mb-2 flex items-center gap-2">
                      <span className="rounded-full bg-current/[0.07] px-2.5 py-0.5 text-[11px] font-semibold text-[color:var(--text-2)]">{g.label}</span>
                      <span className="text-[11px] text-[color:var(--text-3)]">{g.items.length} 部</span>
                    </div>
                    <div className="grid grid-cols-3 gap-2 md:grid-cols-[repeat(auto-fill,minmax(150px,1fr))] md:gap-3">
                      {g.items.map(({ w }) => renderWorkCard(w))}
                    </div>
                  </section>
                ))}
              </div>
            ) : (
              <div className="grid grid-cols-3 gap-2 md:grid-cols-[repeat(auto-fill,minmax(150px,1fr))] md:gap-3">
                {list.map((w) => renderWorkCard(w))}
              </div>
            )}
            {libraryPartial && displayWorks.length > 0 && (
              <div className="mt-4 flex flex-col items-center gap-2">
                <span className="text-[11px] text-[color:var(--text-3)]">已显示 {displayWorks.length} / {libraryTotal || displayWorks.length} 部</span>
                {libraryHasMore && (
                  <button type="button" disabled={libraryLoadingMore} onClick={loadMoreLibrary}
                    className="gbtn h-10 rounded-full px-5 text-[13px] font-semibold disabled:opacity-50">
                    {libraryLoadingMore ? '加载中…' : '加载更多'}
                  </button>
                )}
              </div>
            )}
          </>
        )}

        {page === 'detail' && cur && (
          <div className="flex flex-col gap-3">
          <div className="relative left-1/2 -mt-[calc(68px+env(safe-area-inset-top,0px))] mb-4 w-screen -translate-x-1/2 overflow-hidden md:mb-6 [--heroH:min(46vh,400px)] md:[--heroH:520px]" style={{ height: 'calc(var(--heroH) + env(safe-area-inset-top, 0px) + ' + pagePull.toFixed(1) + 'px)', transition: pagePull ? 'none' : 'height .5s cubic-bezier(.23,1,.32,1)' }}>
            <div className="absolute inset-0">
              {(() => { const ep0 = (((detailSeasonObj && (detailSeasonObj.episodes || detailSeasonObj.eps)) || []) as Any[]).find((e0: Any) => e0 && e0.thumb); const img = cur.has_poster ? posterUrl(cur) : (ep0 && ep0.thumb ? imgUrl((cur.path || '') + '/' + ep0.thumb, ep0.thumb_v) : ''); return img ? <img src={img} alt={cur.title || ''} className="absolute inset-0 size-full object-cover" style={{ objectPosition: 'center 22%' }} /> : <div className="absolute inset-0 flex items-center justify-center bg-white/10 text-6xl font-bold text-white/50">{(cur.title || '?').slice(0, 1)}</div> })()}
              <div className="absolute inset-0" style={{ background: 'linear-gradient(180deg, rgba(0,0,0,0) 28%, rgba(0,0,0,.45) 58%, rgba(0,0,0,.88) 100%)' }} />
              <div className="absolute inset-x-0 bottom-[56px] flex flex-col items-center gap-1.5 px-4 text-center">
                {detailFollowed ? (
                  <span role="status" className="gbtn inline-flex h-10 shrink-0 items-center justify-center rounded-full px-4 text-[13px] font-semibold md:h-11">已追番</span>
                ) : (
                  <button type="button" className="gbtn inline-flex h-10 shrink-0 items-center justify-center rounded-full px-4 text-[13px] font-semibold md:h-11" onClick={() => openChannel(cur, detailSn)}>开始追番</button>
                )}
                {canSwitchDetailSeason ? (
                  <span className="relative inline-flex max-w-full items-center justify-center">
                  <span className="relative inline-flex w-full max-w-full items-center justify-center">
                    <span className="hero-season-label block w-full whitespace-normal break-words px-8 text-center leading-tight font-bold tracking-[-0.02em] !text-white [text-shadow:0_2px_12px_rgba(0,0,0,.55)]" style={{ color: '#fff', WebkitTextFillColor: '#fff', fontSize: 'clamp(20px, 4.8vw, 32px)' }}>{detailSeasonLabel}</span>
                    <svg viewBox="0 0 24 24" className="pointer-events-none absolute right-1 top-1/2 size-5 shrink-0 -translate-y-1/2 text-white drop-shadow-[0_2px_8px_rgba(0,0,0,.55)]" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"><path d="m6 9 6 6 6-6" /></svg>
                    <select aria-label="季度切换" className="absolute inset-0 size-full cursor-pointer appearance-none bg-transparent opacity-0" value={detailSeasonValue} onChange={(e: Any) => { const parts = String(e.target.value || '').split(':'); if (parts[0] === 'w') { openDetail(parts[1]); return } setDetailSeason(Number(parts[2] || 1)); setEpOpen(''); try { window.scrollTo({ top: 0, behavior: 'smooth' }) } catch (err) {} }}>
                      {detailSeasonOptions.map((o: Any) => (<option key={o.value} value={o.value}>{o.label}</option>))}
                    </select>
                  </span>
                </span>
                ) : <h1 className="w-full whitespace-normal break-words px-2 text-[clamp(22px,5vw,34px)] leading-tight font-bold tracking-[-0.02em] text-white [text-shadow:0_2px_12px_rgba(0,0,0,.55)]">{detailTitle}</h1>}
                <div className="flex flex-wrap items-center justify-center gap-2 text-xs text-white/90">
                  {cur.year && <span>{cur.year}</span>}
                  {parseFloat((detailMeta && detailMeta.rating) || cur.rating) > 0 && <span className="font-medium tabular-nums">{'★ ' + ((detailMeta && detailMeta.rating) || cur.rating)}</span>}
                  {detailEpCount ? <span>{detailEpCount} 集</span> : null}
                  {(cur.genres || []).length ? <span>{(cur.genres || []).join(' / ')}</span> : null}
                  {(() => { const fl = follow.find((x) => String(x.id) === String(cur.id)); if (!fl || !(fl.channels || []).length) return null; return <span>追番搜索渠道：{(fl.channels || []).map((c: any, ci: number) => { const url = sourceWebUrl(c); return <span key={String(c)}>{ci > 0 ? ' / ' : ''}{url ? <a href={url} target="_blank" rel="noreferrer" className="underline underline-offset-2">{c}</a> : c}</span> })}</span> })()}
                </div>
              </div>
            </div>
          </div>
          <div className="flex flex-col gap-3">
              <Panel className="p-4">
                <CorrectionTarget label="作品简介" onCorrect={() => setCommunityWork({ ...cur, contributionTarget: { kind: 'work', label: '作品简介' }, communityMode: 'issue' })}>
                  <p className="whitespace-pre-wrap pr-10 text-sm leading-7 opacity-85">{(detailPlot || '暂无简介').slice(0, 800)}</p>
                </CorrectionTarget>
                {(cur.actors || []).length > 0 && (
                  <CorrectionTarget className="mt-4" label="演员与配音" onCorrect={() => setCommunityWork({ ...cur, contributionTarget: { kind: 'work', label: '演员与配音' }, communityMode: 'issue' })}>
                    <div className="mb-2 text-sm font-semibold">演员与配音</div>
                    <div className="flex gap-3 overflow-x-auto pb-1">
                    {(cur.actors || []).map((a: Any, i: number) => (
                      <div key={i} className="flex w-16 shrink-0 flex-col items-center gap-1 text-center">
                        <div className="flex size-12 items-center justify-center overflow-hidden rounded-full bg-white/10 text-base font-bold">
                          {a.image ? <img src={a.image} alt="" loading="lazy" className="size-full object-cover" onError={(e: Any) => { e.currentTarget.style.display = 'none' }} /> : (a.name || '?').slice(0, 1)}
                        </div>
                        <div className="w-full truncate text-[11px] font-medium">{a.name}</div>
                        <div className="w-full truncate text-xs text-[color:var(--text-3)]">{a.role || ''}</div>
                      </div>
                    ))}
                    </div>
                  </CorrectionTarget>
                )}
                {!(cur.actors || []).length &&
                  <div className="mt-3 text-xs opacity-70">暂无匹配的演员信息</div>}
              </Panel>

              {(cur.platforms || []).length > 0 && (
                <Panel className="p-0">
                  <details>
                    <summary className="flex cursor-pointer list-none items-center justify-between gap-2 px-4 py-3 text-sm font-semibold [&::-webkit-details-marker]:hidden">
                      <span>正版观看平台</span>
                      <span className="text-xs font-normal text-[color:var(--text-3)]">{(cur.platforms || []).length} 个 ▾</span>
                    </summary>
                    <div className="border-t border-current/10 px-4 pb-4 pt-3">
                      <div className="flex flex-wrap gap-2">
                        {(cur.platforms || []).map((p: Any, i: number) => (
                          <a key={i} href={p.url} target="_blank" rel="noreferrer"
                             className="inline-flex items-center gap-1 rounded-full bg-current/10 px-3 py-1 text-xs hover:bg-current/15">
                            {p.name || p.site}{(p.regions || []).length ? <span className="opacity-60"> · {(p.regions || []).map((r: any) => r === 'TW' ? '🇨🇳TW' : r === 'HK' ? '🇨🇳HK' : r === 'CN' ? '🇨🇳CN' : r === 'MO' ? '🇨🇳MO' : r).join('/')}</span> : null}
                          </a>
                        ))}
                      </div>
                      <div className="mt-2 text-[10px] text-[color:var(--text-3)]">平台链接来源：bangumi-data（CC BY 4.0）</div>
                    </div>
                  </details>
                </Panel>
              )}
              {(() => {
                const dsn0 = Number(detailSn || 1)
                const so0 = (cur.seasons || []).find((x: Any) => Number(x.season) === dsn0) || detailSeasonObj || null
                const eps0 = so0 ? ((so0.episodes || so0.eps || []) as Any[]).map((x: Any) => Array.isArray(x) ? ({ ep: x[0], name: x[1] }) : x) : []
                const rowMap: Record<string, any> = {}
                const sourceIsBatch = (src: unknown): boolean => {
                  if (!src || typeof src !== 'object') return false
                  if ('batch' in src) {
                    if (src.batch === true) return true
                    if (src.batch === false) return false
                  }
                  return (!('episode' in src) || src.episode === undefined || src.episode === null) &&
                    'episode_range' in src
                }
                for (const e of eps0) for (const src of (e.sources || [])) {
                  const isBatch = sourceIsBatch(src)
                  const group = (src.quality && src.quality.group) || src.group || ''
                  const sourceName = src.source || '未知来源'
                  let batchKey = 'single'
                  let batchLabel = ''
                  if (isBatch) {
                    const rawRange = src.episode_range
                    if (Array.isArray(rawRange) && rawRange.length >= 2 &&
                        Number.isFinite(Number(rawRange[0])) && Number.isFinite(Number(rawRange[1]))) {
                      const a = Number(rawRange[0]), b = Number(rawRange[1])
                      batchKey = 'range:' + a + '-' + b
                      batchLabel = '合集 ' + a + '-' + b
                    } else {
                      batchKey = 'whole'
                      batchLabel = '整季合集'
                    }
                  }
                  const q = (src.quality && typeof src.quality === 'object') ? src.quality : {}
                  const up = String(q.up || (src.bili_ep && src.bili_ep.author) || '').trim()
                  const key = sourceName + '|' + group + '|' + up + '|' + batchKey
                  if (!rowMap[key]) rowMap[key] = { key, source: sourceName, group, up, pageUrl: '', batch: isBatch, batchLabel, count: 0, eps: new Set<number>(), localCount: 0, resRank: 0, res: '', bit: 0, hdr: false, score: null }
                  const row = rowMap[key]
                  if (src.score !== undefined && src.score !== null && Number.isFinite(Number(src.score))) {
                    row.score = row.score === null ? Number(src.score) : Math.max(row.score, Number(src.score))
                  }
                  if (!row.pageUrl && src.page_url) row.pageUrl = String(src.page_url)
                  if (!row.up && up) row.up = up
                  if (isBatch) {
                    row.batch = true
                    row.batchLabel = batchLabel || '整季合集'
                    row.count = 1
                  } else {
                    row.eps.add(Number(e.ep) || 0)
                  }
                  const title = String(src.release_title || src.title || '')
                  const low = title.toLowerCase()
                  let res = String(q.resolution || '').toLowerCase()
                  if (!res) {
                    if (low.includes('2160p') || low.includes('4k')) res = '2160p'
                    else if (low.includes('1080p') || low.includes('1080')) res = '1080p'
                    else if (low.includes('720p')) res = '720p'
                    else if (low.includes('480p')) res = '480p'
                  }
                  const rank = res === '2160p' ? 4 : res === '1080p' ? 3 : res === '720p' ? 2 : res === '480p' ? 1 : 0
                  if (rank > row.resRank) {
                    row.resRank = rank
                    row.res = res === '2160p' ? '2160P' : res ? res.toUpperCase() : ''
                  }
                  let bit = Number(q.bit_depth || 0)
                  if (!bit) {
                    if (/10bit|hi10/.test(low)) bit = 10
                    else if (/8bit/.test(low)) bit = 8
                  }
                  if (bit > row.bit) row.bit = bit
                  if (/hdr10|hdr|dolby|杜比|dovi|\bdv\b/.test(low)) row.hdr = true
                }
                const localEps = downloadedEpisodes(cur, dsn0)
                const rows = Object.values(rowMap).map((r: any) => ({ ...r, count: r.batch ? 1 : r.eps.size,
                  localCount: r.source === 'bilibili' && r.up
                    ? [...r.eps].filter((ep: number) => localEps.some((e: Any) => Number(e.ep) === ep)).length
                    : localCountForGroup(localEps, r.group) }))
                  .sort((a: any, b: any) => ((a.batch ? 1 : 0) - (b.batch ? 1 : 0)) ||
                    (b.count - a.count) || String(a.source).localeCompare(String(b.source)) ||
                    String(a.batchLabel || '').localeCompare(String(b.batchLabel || '')))
                const fl = follow.find((x: Any) => String(x.id) === String(cur.id))
                const _pref = (cur.source_prefs && cur.source_prefs[String(dsn0)]) || null
                const currentUp = (fl && fl.source_ups && fl.source_ups[String(dsn0)]) || (_pref && _pref.up) || ''
                let currentGroup = fl ? ((fl.source_groups && fl.source_groups[String(dsn0)]) || fl.source_group || '') : ''
                if (!currentGroup && _pref && _pref.group) currentGroup = String(_pref.group)
                if (!currentGroup) {
                  const hdone = (dl && dl.history || []).filter((h: Any) => String(h.work || '') === String(cur.id) && String(h.status) === 'done' && h.title)
                  const t = hdone.length ? String(hdone[hdone.length - 1].title || '') : ''
                  const m = t.match(/^[\[【]([^\]】]+)[\]】]/)
                  if (m) currentGroup = m[1]
                }
                let usingDefault = false
                const defGroup = String((so0 && (so0 as Any).default_source_group) || '')
                if (!currentGroup && defGroup) { currentGroup = defGroup; usingDefault = true }
                const flSource = (fl ? String((fl.source_platforms && fl.source_platforms[String(dsn0)]) || '') : '') || (_pref && _pref.source ? String(_pref.source) : '')
                const currentRow = currentGroup
                  ? ((currentUp && rows.find((r: any) => r.group === currentGroup && r.up === currentUp && (!flSource || r.source === flSource))) ||
                     (flSource && rows.find((r: any) => r.group === currentGroup && r.source === flSource)) || rows.find((r: any) => r.group === currentGroup))
                  : (flSource ? rows.find((r: any) => r.source === flSource) : null)
                const currentLabel = currentRow
                  ? ((usingDefault ? '默认来源：' : '当前来源：') + currentRow.source + (currentRow.group ? ' · ' + currentRow.group : '') + (currentRow.up ? ' · UP主：' + currentRow.up : '') + (currentRow.batch ? ' · ' + (currentRow.batchLabel || '整季合集') : ''))
                  : (currentGroup ? ((usingDefault ? '默认来源：' : '当前来源：') + currentGroup)
                    : (rows.length ? ('可下载 ' + rows.length + ' 个来源') : '暂无来源记录'))
                const platformMap: Record<string, any[]> = {}
                for (const row of rows) (platformMap[row.source] = platformMap[row.source] || []).push(row)
                for (const pkey of Object.keys(platformMap)) {
                  platformMap[pkey].sort((a: any, b: any) => (b.count - a.count) || String(a.group).localeCompare(String(b.group)))
                }
                const platforms = Object.keys(platformMap).sort((a, b) => {
                  const ca = platformMap[a].reduce((n: number, r: any) => n + (r.count || 0), 0)
                  const cb = platformMap[b].reduce((n: number, r: any) => n + (r.count || 0), 0)
                  return (cb - ca) || a.localeCompare(b)
                })
                const activePlatform = srcPlatform && platformMap[srcPlatform]
                  ? srcPlatform
                  : ((currentRow && platformMap[currentRow.source]) ? currentRow.source : (platforms[0] || ''))
                const activeGroups = platformMap[activePlatform] || []
                const vp = ((eps0.find((e: Any) => e && e.video_path) || {}) as Any).video_path || ''
                const vdir = vp ? String(vp).replace(/\/[^\/]+$/, '') : ''
                const downloadSource = async (source: string, group: string) => {
                  const placeholderId = showSourcePlaceholder(cur.id, dsn0, source + (group ? ' · ' + group : ''))
                  try {
                    const r = await post('/api/work/download_source', { id: cur.id, season: dsn0, source, group })
                    const errorDetail = r.error || r.message || r.detail || '来源下载请求失败'
                    showBanner(r.ok ? ('已加入下载：' + source + (group ? ' · ' + group : '') + (r.added ? ('（' + r.added + ' 集）') : '')) : ('下载失败：' + errorDetail))
                    clearSourcePlaceholder(placeholderId)
                    if (r.ok) setTimeout(() => api('/api/downloads').then((d) => d.ok && setDl(d)), 1200)
                  } catch (e) {
                    clearSourcePlaceholder(placeholderId)
                    showBanner('下载触发失败')
                  }
                }
                const setDefaultSource = async (source: string, group: string, up = '') => {
                  try {
                    const r = await post('/api/follow/source_pref', { id: cur.id, season: dsn0, source, group, up })
                    showBanner(r.ok ? ('已设为默认下载来源：' + source + (group ? ' · ' + group : '')) : ('设置失败：' + (r.error || '')))
                    if (r.ok) {
                      setCur((c: Any) => c ? { ...c, source_prefs: { ...(c.source_prefs || {}), [String(dsn0)]: { source, group, ...(up ? { up } : {}) } } } : c)
                      const followedNow = follow.some((f: Any) => String(f.id) === String(cur.id))
                      if (followedNow || !r.pending_follow) {
                        await loadFollow()
                        setConfirmDlg({
                          title: '已切换默认来源',
                          desc: '默认来源已设为 ' + source + (group ? ' · ' + group : '') + '。是否根据新的来源重新下载该季度视频？',
                          okLabel: '重新下载',
                          run: async () => { await downloadSource(source, group) },
                        })
                      }
                    }
                  } catch (e) { showBanner('设置失败') }
                }
                return <CorrectionTarget label="视频来源" posClass="right-7 top-1" onCorrect={() => setCommunityWork({ ...cur, contributionTarget: { kind: 'source', label: '视频来源' }, communityMode: 'issue' })}>
                <Panel className="p-4">
                  <div className="flex w-full items-center gap-2">
                    <button type="button" aria-expanded={srcOpen} className="flex min-w-0 flex-1 items-center gap-2 text-left" onClick={() => setSrcOpen((v) => !v)}>
                      <span className="shrink-0 text-sm font-semibold">视频来源</span>
                      <span className="min-w-0 flex-1 truncate text-right text-xs text-[color:var(--text-3)]">{currentLabel}</span>
                      <span className="shrink-0 text-xs text-[color:var(--text-3)]">{srcOpen ? '▴' : '▾'}</span>
                    </button>
                    <button type="button" aria-label="刷新视频来源" title="刷新视频来源"
                      className="shrink-0 rounded-full border border-current/15 px-2 py-0.5 text-[10px] font-semibold text-[color:var(--text-2)] hover:bg-current/10"
                      onClick={(e: Any) => { e.stopPropagation(); void startSourceRefresh(String(cur.id), dsn0) }}>刷新</button>
                  </div>
                  {srcOpen && (
                    <div className="mt-3 flex flex-col gap-2">
                      {(() => {
                        const t = srcRefresh && String(srcRefresh.work_id) === String(cur.id) ? srcRefresh : null
                        if (!t) return null
                        const errs = (t.errors || []).filter(Boolean)
                        return <div role="status" aria-live="polite" className="rounded-xl border border-current/10 bg-current/[0.03] px-3 py-2 text-[11px] leading-5">
                          {t.running ? (
                            <div>{t.total ? `正在刷新来源 ${Number(t.done || 0)}/${Number(t.total || 0)}` : '正在刷新来源'}{t.current ? (' · 当前：' + t.current) : ''}</div>
                          ) : t.status === 'failed' ? (
                            <div className="text-red-500">失败原因：{t.error || errs[0] || '未知错误'}</div>
                          ) : (
                            <div>已更新 {Number(t.updated || 0)} 条{errs.length ? (' · 失败原因：' + errs.slice(0, 2).join('；')) : ''}</div>
                          )}
                          {t.running && errs.length > 0 && <div className="mt-0.5 text-[color:var(--text-3)]">失败原因：{errs.slice(0, 2).join('；')}</div>}
                        </div>
                      })()}
                      {rows.length ? (
                        <>
                          <div className="flex flex-wrap gap-1.5">
                            {platforms.map((pkey: string) => {
                              const on = pkey === activePlatform
                              return <button key={pkey} type="button" onClick={() => setSrcPlatform(pkey)}
                                className={'rounded-full border px-2.5 py-1 text-[11px] font-semibold ' + (on ? 'border-[var(--accent)] bg-[var(--accent)] text-white' : 'border-current/15 bg-current/[0.04] text-[color:var(--text-2)]')}>
                                {pkey}
                                <span className="ml-1 opacity-70">{platformMap[pkey].length}</span>
                                {currentRow && currentRow.source === pkey && <span className="ml-1">●</span>}
                              </button>
                            })}
                          </div>
                          <div className="flex flex-col gap-1.5">
                            {activeGroups.map((row: any) => {
                              const active = currentRow ? row.key === currentRow.key : (!!currentGroup && row.group === currentGroup)
                              return <div key={row.key} className={'flex items-center gap-1.5 rounded-xl border px-2.5 py-2 text-xs ' + (active ? 'border-[var(--accent)] bg-[var(--accent)]/10' : 'border-transparent bg-current/[0.04]')}>
                                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                                  <span className="flex min-w-0 flex-wrap items-center gap-1">
                                    {sourceLinkUrl(row.source, row.pageUrl)
                                      ? <a href={sourceLinkUrl(row.source, row.pageUrl)} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()} className="min-w-0 truncate font-medium text-[var(--accent)] underline underline-offset-2" title={row.group || row.batchLabel || ''}>{row.group || (row.batch ? row.batchLabel : '未命名字幕组')}</a>
                                      : <span className="min-w-0 truncate font-medium" title={row.group || row.batchLabel || ''}>{row.group || (row.batch ? row.batchLabel : '未命名字幕组')}</span>}
                                    {row.up && <span className="rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-semibold leading-none">UP主：{row.up}</span>}
                                    {row.localCount > 0 && <span title={'该来源对应的本地视频已存在 ' + row.localCount + ' 集'} className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-emerald-600 dark:text-emerald-400">本地已有 {row.localCount} 集</span>}
                                    {row.batch && row.group && <span className="rounded bg-[var(--accent)]/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-[var(--accent)]">{row.batchLabel || '整季合集'}</span>}
                                    {row.res && <span className="rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-semibold leading-none">{row.res}</span>}
                                    {row.bit > 0 && <span className="rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-semibold leading-none">{row.bit}bit</span>}
                                    {row.hdr && <span className="rounded bg-[var(--accent)]/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-[var(--accent)]">HDR</span>}
                                  </span>
                                  <span className="text-[10px] opacity-60">{row.batch ? '合集来源 · 一次下载' : (row.count + ' 个视频')}{row.score !== null ? ' · 来源评分 ' + row.score : ''}</span>
                                </span>
                                {!active && <button type="button" className="shrink-0 rounded-full border border-current/20 px-2 py-1 text-[10px] font-semibold" onClick={() => setDefaultSource(row.source, row.group, row.up)}>设为默认</button>}
                                <button type="button" className="shrink-0 rounded-full bg-[var(--accent)] px-2 py-1 text-[10px] font-semibold text-white" onClick={() => downloadSource(row.source, row.group)}>下载</button>
                              </div>
                            })}
                          </div>
                        </>
                      ) : <div className="text-xs opacity-70">暂无来源记录</div>}
                      {vdir && (
                        <button type="button" className="mt-1 w-full rounded-xl bg-current/[0.04] px-3 py-2 text-left text-[11px] leading-5 transition-colors hover:bg-current/[0.08]"
                          onClick={() => openStorageDir(vdir)}>
                          <div className="font-semibold">视频文件存放位置</div>
                          <div className="break-all text-[color:var(--text-3)] underline underline-offset-2">{vdir}</div>
                        </button>
                      )}
                    </div>
                  )}
                </Panel>
                </CorrectionTarget>
              })()}
              <Panel className="p-4">
                <div className="mb-2 text-sm font-semibold">剧集</div>
                <div className="flex flex-col gap-2">
                  {(detailSeasonObj ? [detailSeasonObj] : []).flatMap((s: Any) => {
                    const eps = s.episodes || (s.eps || []).map((x: Any) => Array.isArray(x) ? ({ ep: x[0], name: x[1] }) : x)
                    return eps.map((e: Any) => {
                      const key = s.season + '-' + e.ep
                      const segs = skip[key] || []
                      const fmt = (t: number) => Math.floor(t / 60) + ':' + String(Math.round(t % 60)).padStart(2, '0')
                      const open = epOpen === key
                      const thumbUrl = e.thumb
                        ? imgUrl((cur.path || '') + '/' + e.thumb, e.thumb_v)
                        : ((cur.has_poster || cur.poster) ? posterUrl(cur) : '')
                      const epVideos = (Array.isArray(e.videos) && e.videos.length)
                        ? e.videos
                        : (e.video_path ? [{ path: e.video_path, name: e.video_name || '', size: e.video_size || 0, source_label: e.download_source_label || '' }] : [])
                      return (
                        <CorrectionTarget key={key} label={'S' + s.season + ' E' + e.ep}
                          className="group/ep rounded-xl bg-current/[0.04]" placement="bottom"
                          onCorrect={() => setCommunityWork({ ...cur, contributionTarget: { kind: 'episode', season: s.season, episode: e.ep, label: '第' + s.season + '季第' + e.ep + '集' }, communityMode: 'issue' })}>
                        <div className="overflow-hidden rounded-xl">
                          <div className="flex w-full items-start gap-3 p-2 pr-6 text-left">
                            <button type="button" className="flex w-[112px] shrink-0 flex-col gap-1 text-left"
                              aria-label={'查看第' + e.ep + '集视频信息'} title={epVideos.length ? '点击查看本集视频信息' : '暂无视频信息'}
                              onClick={(ev: Any) => { ev.stopPropagation(); setVideoPopup({ season: s.season, ep: e.ep, videos: epVideos }) }}>
                              <span className="relative block aspect-video w-full overflow-hidden rounded-lg bg-black/10">
                                {thumbUrl ? (
                                  <img src={thumbUrl} alt="" loading="lazy" className="relative z-10 size-full object-cover" onError={(ev: Any) => { ev.currentTarget.style.display = 'none' }} />
                                ) : null}
                                <span className="absolute left-1 top-1 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">{'E' + String(e.ep).padStart(2, '0')}</span>
                                {parseFloat(e.rating) > 0 && (
                                  <span className="absolute right-1 top-1 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">{'★ ' + e.rating}</span>
                                )}
                                {e.video_path && (
                                  <span title="已有视频" className="absolute bottom-1 left-1 z-20 inline-flex items-center gap-1 rounded-full bg-black/70 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-white shadow-sm backdrop-blur-sm">
                                    <svg viewBox="0 0 24 24" className="size-2.5" fill="currentColor"><path d="M8 5v14l11-7z" /></svg>视频
                                  </span>
                                )}
                              </span>

                            </button>
                            <button type="button" className="flex min-w-0 flex-1 flex-col gap-1 text-left" onClick={() => setEpOpen(open ? '' : key)}>
                              <span className="flex items-start gap-1.5">
                                <span className="min-w-0 flex-1 whitespace-normal break-words text-[15px] font-semibold leading-snug">{cleanEpisodeName(e.name, detailTitle)}</span>
                              </span>
                              <span className={'text-xs leading-5 text-[color:var(--text-3)] ' + (open ? '' : 'line-clamp-2')}>{e.plot || '暂无简介'}</span>

                              {(e.aired || segs.length > 0) && (
                                <span className="flex flex-wrap items-center gap-1.5 text-[10px] text-[color:var(--text-3)]">
                                  {e.aired && <span>{e.aired}</span>}
                                  {segs.length > 0 && <span className="rounded-full bg-current/10 px-2 py-0.5">{segs.map((sg: Any) => (sg.type === 'Intro' ? 'OP ' : sg.type === 'Outro' ? 'ED ' : sg.type + ' ') + fmt(sg.start) + '-' + fmt(sg.end)).join(' · ')}</span>}
                                </span>
                              )}

                            </button>
                          </div>
                          {open && e.has_danmaku && <a className="mx-3 mb-2 inline-block text-xs text-[var(--accent)]"
                            href={'/api/work/danmaku?id=' + encodeURIComponent(cur.id) + '&season=' + s.season + '&episode=' + e.ep}
                            download>下载本集弹幕数据</a>}
                        </div>
                        </CorrectionTarget>
                      )
                    })
                  })}
                </div>
                {!(cur.seasons || []).some((s: Any) => ((s.episodes || s.eps || []) as Any[]).length > 0) && (
                  <div className="px-1 py-3 text-xs text-[color:var(--text-3)]">暂无剧集信息</div>
                )}
              </Panel>
            </div>
          </div>
        )}

        {page === 'follow' && (
          <div>
            <div className="mb-3 flex items-center justify-between gap-2">
              <h2 className="text-lg font-bold tracking-[-0.01em] tabular-nums">我在追的（{follow.length}）</h2>

            </div>
            {follow.length === 0 && <Panel className="flex min-h-[240px] flex-col items-center justify-center gap-2 p-8 text-center text-sm text-[color:var(--text-3)]">还没有追番。去媒体库点进作品，点「开始追番」吧。</Panel>}
            {follow.length > 0 && (
              <div className="flex flex-col gap-4">
                <section>
                  <div className="mb-2 flex items-baseline justify-between gap-2">
                    <h3 className="text-sm font-semibold opacity-90">按加入追番时间</h3>
                    <span className="text-[11px] text-[color:var(--text-3)]">最新加入 · 横向滑动</span>
                  </div>
                  <div className="flex gap-2 overflow-x-auto pb-2" style={{ scrollbarWidth: 'thin' }}>
                    {addedEntries.map((e: Any) => {
                      const w = e.work || works.find((x) => String(x.id) === String(e.id)) || { id: e.id, title: e.name || e.id }
                      return (
                        <Panel key={'added-' + e.id} className="card-lift relative w-[124px] shrink-0 cursor-pointer overflow-hidden !rounded-[18px] p-0 active:scale-[0.98]" {...ctxHandlers(w)} onClick={() => { if (ctxRef.current) { closeCtx(); return } openDetail(e.id) }}>
                          <div className="relative aspect-[2/3] overflow-hidden bg-white/5">
                            <PosterArt w={w} title={w.title} />
                            {(() => { const sn = Number(w && w.season_number) || 0; return sn > 1 && w.library !== '电影' ? <span className="absolute left-1.5 top-1.5 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-white shadow-sm backdrop-blur-sm">{seasonBadgeText(sn)}</span> : null })()}
                            {parseFloat(w.rating) > 0 && <span className="absolute right-1.5 top-1.5 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[11px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">{'★ ' + w.rating}</span>}
                            {workEpisodeCount(w) > 0 && <span className="absolute bottom-1.5 right-1.5 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">{workEpisodeCount(w)} 集</span>}
                          </div>
                          <div className="px-2 py-1">
                            <div className="truncate text-[13px] font-semibold leading-snug tracking-[-0.01em]" title={w.title}>{w.title}</div>
                          </div>
                        </Panel>
                      )
                    })}
                  </div>
                </section>
                {quarterGroups.map(([q, items]: [string, Any[]]) => {
                  const isCurrent = q === currentQuarter
                  const sortedItems = [...items].sort((a, b) => String(a.air_start || '').localeCompare(String(b.air_start || '')) || String(a.e.work?.title || a.e.name || '').localeCompare(String(b.e.work?.title || b.e.name || ''), 'zh-Hans-CN'))
                  const renderCards = (list: Any[]) => (
                    <div className="grid grid-cols-[repeat(auto-fill,124px)] gap-2">
                      {list.map(({ e, seasons }: Any) => {
                        const w = e.work || works.find((x) => String(x.id) === String(e.id)) || { id: e.id, title: e.name || e.id }
                        const label = w.title
                        const sns = (seasons || []).map((x: Any) => Number(x)).filter((n: number) => Number.isFinite(n) && n > 0)
                        const explicitSn = Number(w && w.season_number) || 0
                        const followSn = explicitSn > 0 ? explicitSn : (sns.length ? Math.max(...sns) : 0)
                        const snTag = w.library === '电影' || followSn <= 1 ? '' : seasonBadgeText(followSn)
                        return (
                          <Panel key={q + '-' + e.id + '-' + (seasons || []).join('_')} className="card-lift relative w-[124px] cursor-pointer overflow-hidden !rounded-[18px] p-0 active:scale-[0.98]" {...ctxHandlers(w)} onClick={() => { if (ctxRef.current) { closeCtx(); return } openDetail(e.id, (seasons && seasons.length) ? seasons[0] : null) }}>
                            <div className="relative aspect-[2/3] overflow-hidden bg-white/5">
                              <PosterArt w={w} title={w.title} />
                              {snTag && <span className="absolute left-1.5 top-1.5 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-white shadow-sm backdrop-blur-sm">{snTag}</span>}
                              {parseFloat(w.rating) > 0 && <span className="absolute right-1.5 top-1.5 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[11px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">{'★ ' + w.rating}</span>}
                              {workEpisodeCount(w, seasons) > 0 && <span className="absolute bottom-1.5 right-1.5 z-20 rounded-full bg-black/60 px-1.5 py-0.5 text-[10px] font-semibold leading-none tabular-nums text-white shadow-sm backdrop-blur-sm">{workEpisodeCount(w, seasons)} 集</span>}
                            </div>
                            <div className="px-2 py-1">
                              <div className="truncate text-[13px] font-semibold leading-snug tracking-[-0.01em]" title={label}>{label}</div>
                            </div>
                          </Panel>
                        )
                      })}
                    </div>
                  )
                  return (
                    <section key={q}>
                      <div className="mb-2 flex items-baseline justify-between gap-2">
                        <h3 className="text-sm font-semibold opacity-90">{shortQuarter(q)}</h3>
                        <span className="text-[11px] text-[color:var(--text-3)]">{items.length} 部{isCurrent ? ' · 正在播出' : ''}</span>
                      </div>
                      {isCurrent ? (
                        <div className="flex flex-col gap-3">
                          {['周一', '周二', '周三', '周四', '周五', '周六', '周日', '未定'].map((label, idx) => {
                            const sub = sortedItems.filter((x: Any) => (x.weekday == null ? 7 : Number(x.weekday)) === idx)
                            if (!sub.length) return null
                            return (
                              <div key={q + '-' + label}>
                                <div className="mb-1.5 flex items-center gap-2">
                                  <span className="rounded-full bg-current/[0.07] px-2.5 py-0.5 text-[11px] font-semibold text-[color:var(--text-2)]">{label}</span>
                                  <span className="text-[11px] text-[color:var(--text-3)]">{sub.length} 部</span>
                                </div>
                                {renderCards(sub)}
                              </div>
                            )
                          })}
                        </div>
                      ) : renderCards(sortedItems)}
                    </section>
                  )
                })}
              </div>
            )}
          </div>
        )}

        {page === 'downloads' && (
          <div className="flex flex-col gap-3">
            <Panel className="p-4">
              <div className="text-sm font-semibold">下载引擎</div>
              <div className="mt-2 text-xs text-[color:var(--text-3)]">任务 {((dl && dl.tasks) || []).length} 个 · 历史 {((dl && dl.history) || []).length} 条 · 弹幕记录 {((dl && dl.danmu_history) || []).length} 条</div>
            </Panel>
            <Panel className="p-4">
              <div className="mb-2 text-sm font-semibold">元数据刷新</div>
              {metaJob ? (
                <div className="text-xs leading-6">
                  <div className="flex flex-wrap items-center gap-2">
                    <span>{metaJob.title || metaJob.kind} · {metaJob.paused ? '已暂停' : (metaJob.running ? (metaJob.total ? '运行中 ' + (metaJob.done || 0) + '/' + metaJob.total : '运行中 · 正在查询数据…') : (metaJob.error || '完成'))}</span>
                    {metaJob.running && (
                      <span className="ml-auto flex gap-1.5">
                        <Btn size="sm" className="!h-9 !px-3 !text-xs" onClick={() => post('/api/meta/pause', { paused: !metaJob.paused }).then((r: Any) => { if (r && r.ok) loadMetaJob(); else showBanner('操作失败：' + ((r && r.error) || '')) })}>{metaJob.paused ? '继续' : '暂停'}</Btn>
                        <Btn size="sm" className="!h-9 !px-3 !text-xs" onClick={() => post('/api/meta/cancel', {}).then((r: Any) => { if (r && r.ok) { loadMetaJob(); showBanner('已请求终止元数据任务') } else showBanner('操作失败：' + ((r && r.error) || '')) })}>终止</Btn>
                      </span>
                    )}
                  </div>
                  <div className="mt-1 h-2 w-full overflow-hidden rounded-full bg-white/10">
                    <div className={'h-full rounded-full bg-[var(--accent)] transition-all ' + (metaJob.running && !metaJob.total ? 'animate-pulse' : '')}
                      style={{ width: metaJob.total ? Math.min(100, Math.round(((metaJob.done || 0) / metaJob.total) * 100)) + '%' : (metaJob.running ? '35%' : '0%') }} />
                  </div>
                  {(metaJob.results || []).slice(-5).reverse().map((r: Any, i: number) => (
                    <div key={i} className="truncate text-[color:var(--text-3)]">{r.name} · {r.status} {r.note || ''}</div>
                  ))}
                </div>
              ) : <div className="text-xs text-[color:var(--text-3)]">暂无元数据任务</div>}
              {metaHist.length > 0 && (
                <div className="mt-3 border-t border-current/10 pt-2">
                  <button type="button" aria-expanded={metaHistOpen}
                    className="mb-1 flex w-full items-center justify-between gap-2 text-left text-xs font-semibold text-[color:var(--text-3)]"
                    onClick={() => setMetaHistOpen((v) => !v)}>
                    <span>历史任务 · {metaHist.length}</span>
                    <span className="shrink-0 font-normal">{metaHistOpen ? '收起 ▴' : '展开 ▾'}</span>
                  </button>
                  {metaHistOpen && metaHist.slice(0, 6).map((j: Any, i: number) => {
                    const when = Number(j.ended || j.started || 0)
                    return (
                      <div key={i} className="flex items-start gap-2 py-1 text-xs opacity-75">
                        <span className="min-w-0 flex-1">
                          <span className="block whitespace-normal break-words">{metaLabels[j.kind] || j.kind} {j.target_display || j.target_title || j.title || ''}{j.source ? (' · 来源：' + j.source) : ''}</span>
                          {when ? <span className="block text-[color:var(--text-3)]">{new Date(when * 1000).toLocaleString()}</span> : null}
                          {j.changelog ? <details className="mt-1"><summary className="cursor-pointer text-[color:var(--accent)]">查看中文变更说明</summary><p className="mt-1 whitespace-normal break-words leading-5">{j.changelog}</p></details> : null}
                          {j.kind === 'backfill_history' && j.running && (j.total || 0) > 0 ? (
                            <div className="mt-1 h-1 w-full overflow-hidden rounded-full bg-white/10">
                              <div className="h-full rounded-full bg-[var(--accent)] transition-all" style={{ width: Math.min(100, Math.round(((j.done || 0) / Math.max(1, j.total || 1)) * 100)) + '%' }} />
                            </div>
                          ) : null}
                        </span>
                        <span className="shrink-0 tabular-nums">{j.kind === 'meta_git' ? ((j.total_works || 0) + ' 部') : j.kind === 'meta_git_cleanup' ? (j.freed_bytes ? fmtSize(j.freed_bytes) : ((j.versions_removed || 0) + ' 版')) : j.kind === 'backfill_history' ? ((j.ok || 0) + '/' + (j.total || 0) + ' 季') : ((j.done || 0) + '/' + (j.total || 0))}</span>
                        <span className="shrink-0">{j.error ? '失败' : j.running ? '运行中' : '完成'}</span>
                      </div>
                    )
                  })}
                </div>
              )}
            </Panel>
            <Panel className="p-4">
              <button type="button" aria-expanded={danmuOpen}
                className="flex w-full items-center gap-2 text-left"
                onClick={() => setDanmuOpen((v) => !v)}>
                <span className="shrink-0 text-sm font-semibold">弹幕下载记录</span>
                <span className="min-w-0 flex-1 truncate text-right text-xs text-[color:var(--text-3)]">
                  {((dl && dl.danmu_history) || []).length} 条 · SSE 实时刷新
                </span>
                <span className="shrink-0 text-xs text-[color:var(--text-3)]">{danmuOpen ? '▴' : '▾'}</span>
              </button>
              {danmuOpen && (
                <div className="mt-3 border-t border-current/10">
                  <div className="max-h-80 overflow-auto">
                    {(((dl && dl.danmu_history) || []) as Any[]).slice(0, DANMU_HISTORY_RECENT_LIMIT).map((r: Any) => {
                      const st = String(r.status || '')
                      const cls = st === 'failed' ? 'text-red-500' : st === 'saved' ? 'text-emerald-500' : st === 'queued' ? 'text-amber-500' : 'opacity-60'
                      const label = st === 'triggered' ? '触发' : st === 'saved' ? '已保存' : st === 'queued' ? '插件排队' : st === 'skipped' ? '跳过' : st === 'failed' ? '失败' : st
                      return (
                        <div key={r.id || r.seq} className="border-t border-current/5 py-1.5 text-xs first:border-t-0" data-danmu-status={st}>
                          <div className="flex flex-wrap items-center gap-2">
                            <span className={'shrink-0 font-semibold ' + cls}>{label}</span>
                            <span className="min-w-0 flex-1 break-words">{r.series || '未知作品'}{r.season || r.episode ? ' · ' + (r.season ? 'S' + String(r.season).padStart(2, '0') : '') + (r.episode ? 'E' + String(r.episode).padStart(2, '0') : '') : ''}{r.episode_name ? ' · ' + r.episode_name : ''}</span>
                            <span className="shrink-0 text-[10px] text-[color:var(--text-3)]">{r.time || (r.at ? fmtHistTime(Number(r.at)) : '')}</span>
                          </div>
                          <div className="mt-0.5 break-words text-[10px] text-[color:var(--text-3)]">
                            {r.provider ? ('源站 ' + r.provider) : ''}
                            {r.item_id ? (' · item_id ' + r.item_id) : ''}
                            {r.message ? (' · ' + r.message) : ''}
                          </div>
                          {r.error ? <div className="mt-0.5 break-words text-[10px] text-red-500">错误：{r.error}</div> : null}
                        </div>
                      )
                    })}
                    {!((dl && dl.danmu_history) || []).length && <div className="py-2 text-xs text-[color:var(--text-3)]">暂无弹幕下载记录（播放剧集时会自动触发并记录）</div>}
                  </div>
                  {((dl && dl.danmu_history) || []).length > 0 && (
                    <div className="border-t border-current/10 py-2 text-xs text-[color:var(--text-3)]">
                      仅显示最近 {DANMU_HISTORY_RECENT_LIMIT} 条{((dl && dl.danmu_history) || []).length > DANMU_HISTORY_RECENT_LIMIT ? ('（共 ' + ((dl && dl.danmu_history) || []).length + ' 条）') : ''}
                    </div>
                  )}
                </div>
              )}
            </Panel>
            <Panel className="p-4">
              <button type="button" aria-expanded={imageCacheOpen}
                className="flex w-full items-center gap-2 text-left"
                onClick={() => {
                  const next = !imageCacheOpen
                  imageCacheOpenRef.current = next
                  setImageCacheOpen(next)
                  if (next) loadImageCache(true)
                }}>
                <span className="shrink-0 text-sm font-semibold">缓存记录</span>
                <span className="min-w-0 flex-1 truncate text-right text-xs text-[color:var(--text-3)]">
                  {imageCacheSummary
                    ? (Number(imageCacheSummary.count || 0) + ' 条 · ' + (fmtSize(imageCacheSummary.total_bytes) || '0 B'))
                    : '统计中…'}
                </span>
                <span className="shrink-0 text-xs text-[color:var(--text-3)]">{imageCacheOpen ? '▴' : '▾'}</span>
              </button>
              <div className="mt-1 text-[10px] text-[color:var(--text-3)]">
                仅统计实际下载的图片；打开或读取不会更新下载时间，按缓存保留天数清理。
              </div>
              {imageCacheOpen && (
                <div className="mt-3 border-t border-current/10" aria-busy={imageCacheLoading}>
                  <div className="max-h-80 overflow-auto">
                    {imageCacheLoading ? (
                      <div className="py-2 text-xs text-[color:var(--text-3)]">加载中…</div>
                    ) : imageCacheError ? (
                      <div className="py-2 text-xs text-[color:var(--text-3)]">{imageCacheError}</div>
                    ) : (imageCache.items || []).length ? (imageCache.items || []).map((it: Any, i: number) => (
                      <div key={it.path || it.relative_path || i} className="border-b border-current/5 py-1.5 text-xs last:border-b-0">
                        <div className="break-all">{it.path || it.relative_path}</div>
                        <div className="mt-0.5 flex flex-wrap gap-x-3 text-[10px] text-[color:var(--text-3)]">
                          <span>{fmtSize(it.size) || '0 B'}</span>
                          <span>下载 {it.downloaded_at ? new Date(Number(it.downloaded_at) * 1000).toLocaleString() : '—'}</span>
                        </div>
                      </div>
                    )) : <div className="py-2 text-xs text-[color:var(--text-3)]">暂无图片缓存记录</div>}
                  </div>
                  {(imageCache.items || []).length > 0 && (
                    <div className="border-t border-current/10 py-2 text-xs text-[color:var(--text-3)]">
                      仅显示最近 {IMAGE_CACHE_RECENT_LIMIT} 条{imageCacheTotal > (imageCache.items || []).length ? ('（共 ' + imageCacheTotal + ' 条）') : ''}
                    </div>
                  )}
                </div>
              )}
            </Panel>
            <Panel className="p-4">
              <div className="mb-2 flex items-baseline justify-between gap-2">
                <div className="text-sm font-semibold">下载历史</div>
                <div className="text-[11px] text-[color:var(--text-3)]">按作品/系列分组 · {new Set(historyGroups.map((g: Any) => String(g.ownerKey || g.key))).size} 部 / {historyGroups.reduce((n: number, g: Any) => n + (g.items || []).length, 0)} 条</div>
              </div>
              {historyGroups.map((g: Any) => {
                const open = !!histOpen[g.key]
                const failedItems = (g.items as Any[]).filter((h: Any) => h && (h.status === 'failed' || h.error))
                const failed = failedItems.length
                const latest = g.latestItem || g.items[0] || {}
                return (
                  <div key={g.key} className="border-b border-current/10">
                    <div className="flex w-full items-center gap-2 py-1.5">
                      <button type="button" className="flex min-w-0 flex-1 items-center gap-2 text-left" onClick={() => setHistOpen((m) => ({ ...m, [g.key]: !m[g.key] }))}>
                        <svg viewBox="0 0 24 24" className={'size-3.5 shrink-0 transition-transform ' + (open ? 'rotate-90' : '')} fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="m9 6 6 6-6 6" /></svg>
                        <span className="min-w-0 flex-1 truncate text-[13px] font-semibold">{g.title}</span>
                        <span className="shrink-0 text-[11px] text-[color:var(--text-3)]">{latest.at ? fmtHistTime(Number(latest.at)) + ' · ' : ''}{(g.items as Any[]).length} 条{failed ? ' · ' + failed + ' 失败' : ''}</span>
                      </button>
                      {failed ? (
                        <button type="button" className="shrink-0 rounded-full bg-red-500/15 px-2 py-0.5 text-[10px] font-semibold text-red-500"
                          onClick={(e: Any) => { e.stopPropagation(); retryDownloads(failedItems) }}>重试</button>
                      ) : null}
                    </div>
                    {open && (
                      <div className="pb-1 pl-5">
                        {(g.items as Any[]).map((h: Any, i: number) => (
                          <div key={i} data-testid="download-history-row" className="flex items-start gap-2 border-t border-current/5 py-1.5 text-xs">
                            <div className="min-w-0 flex-1">
                              <div className="break-words" title={h.name || h.title || ''}>
                                {h.ep ? ('第' + h.ep + '集') : (h.title || h.name || '未知文件')}
                                {h.season && h.ep ? ' · S' + String(h.season || 1).padStart(2, '0') + 'E' + String(h.ep).padStart(2, '0') : ''}
                                {histDownloadType(h) ? <span className="ml-1.5 rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-normal text-[color:var(--text-3)]">{histDownloadType(h)}</span> : null}
                              </div>
                              {h.ep && (h.name || h.title) ? <div className="mt-0.5 break-words text-[10px] leading-4 text-[color:var(--text-3)]" title={h.name || h.title}>{h.name || h.title}</div> : null}
                              {(() => {
                                const done = h.status === 'done'
                                const exists = done && !!h.preexisting
                                const ts = Number(done ? (h.done_at || h.finished_at || h.at) : (h.started_at || h.added || h.at)) || 0
                                const sz = done ? fmtSize(h.size_bytes ?? h.size ?? h.file_size) : ''
                                return ts ? <div className="mt-0.5 text-[10px] text-[color:var(--text-3)]">{exists ? '已存在 ' : done ? '完成 ' : '启动 '}{fmtHistTime(ts)}{sz ? ' · ' + sz : ''}</div> : null
                              })()}
                            </div>
                            <span className={'max-w-[45%] break-words text-right ' + (h.status === 'failed' || h.error ? 'text-red-500' : 'opacity-60')}>
                              {(h.status === 'done' && !!h.preexisting) ? '已存在' : h.status === 'done' ? '已完成'
                                : h.status === 'failed' ? ('失败：' + (h.error || h.warning || h.accel_message || '下载失败'))
                                : h.status === 'searching' ? (h.source_refresh ? String(h.state || '正在获取视频来源') : '查找片源中…')
                                : h.status === 'queued' ? (h.state ? String(h.state) : (h.progress != null ? ('已找到片源 ' + h.progress + '%') : '已找到片源，准备下载'))
                                : (h.warning || h.accel_message || h.state || h.status || '')}
                              {(h.status === 'failed' || h.error) && h.work && h.ep ? (
                                <button type="button" className="ml-1 rounded-full bg-red-500/15 px-2 py-0.5 text-[10px] font-semibold text-red-500" onClick={(e: Any) => { e.stopPropagation(); retryDownloads([h]) }}>重试</button>
                              ) : null}
                            </span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )
              })}
              {(!dl || !(dl.history || []).length) && <div className="text-xs text-[color:var(--text-3)]">暂无记录</div>}
            </Panel>
          </div>
        )}

        {page === 'storage' && (
          metaAnalysisOpen ? (
            <MetaStorageAnalysis onBack={() => setMetaAnalysisOpen(false)} />
          ) : (typeof window !== 'undefined' && (window.matchMedia('(max-width: 640px)').matches || /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || ''))) ? (
            <>
              <MetaStoragePanel onOpen={() => setMetaAnalysisOpen(true)} />
              <MobileStorageBrowser mounts={mounts} target={storageTarget} onTargetConsumed={() => setStorageTarget(null)} />
            </>
          ) : (
            <>
              <MetaStoragePanel onOpen={() => setMetaAnalysisOpen(true)} />
              <Panel className="p-4">
                <div className="mb-2 text-[15px] font-semibold tracking-[-0.01em]">存储目录</div>
                <div className="mb-2 text-xs text-[color:var(--text-3)]">点文件夹逐级展开（挂载的添加/删除/测试在「设置 → 存储与下载」）</div>
                {mounts.map((m: Any) => (
                  <div key={m.id} className="border-b border-current/10 py-1 last:border-b-0">
                    <TreeNode mid={m.id} name={m.name} path="" tag={m.fixed ? "本地" : m.type}
                      autoPath={storageTarget && String(storageTarget.mid) === String(m.id) ? (storageTarget.segments || []) : undefined}
                      onAutoPathDone={storageTarget && String(storageTarget.mid) === String(m.id) ? () => setStorageTarget(null) : undefined} />
                  </div>
                ))}
                {mounts.length === 0 && <div className="py-4 text-center text-xs text-[color:var(--text-3)]">还没有挂载，去设置里添加 115 / 夸克</div>}
              </Panel>
            </>
          )
        )}

        {page === 'settings' && cfg && (
          <>
          <button type="button" onClick={() => goPage('help')} className="mb-3 flex w-full items-center justify-between gap-2 rounded-[18px] border border-[color:var(--hairline)] bg-[color:var(--surface)]/70 px-4 py-3 text-left transition-colors hover:bg-black/[0.03] dark:hover:bg-white/[0.05]">
            <span className="text-sm font-semibold">关于</span>
            <span className="flex items-center gap-2 text-xs text-[color:var(--text-3)]">{about?.version ? 'v' + about.version : ''}<span className="text-base leading-none">›</span></span>
          </button>
          <Settings
            about={about} cfg={cfg} setCfg={setCfg} loadLibrary={loadLibrary} theme={theme} setTheme={setTheme}
            jfUsers={jfUsers}
            wiz={wiz} setWiz={setWiz}
            jfNewName={jfNewName} setJfNewName={setJfNewName} jfNewPass={jfNewPass} setJfNewPass={setJfNewPass}
            jfMsg={jfMsg} addJfUser={addJfUser} delJfUser={delJfUser}
            startQR={startQR} mounts={mounts} loadMounts={loadMounts} testMount={testMount} delMount={delMount}
            biliSt={biliSt} loadBili={loadBili} setConfirmDlg={setConfirmDlg}
            loadJfUsers={loadJfUsers} toggleTheme={toggleTheme}
            setSettingsDirty={setSettingsDirty}
            openMigrate={(from: string, to: string) => setConfirmDlg({ title: '复制元数据到新目录？', desc: '会把原目录的元数据复制一份到新目录（只复制，不移动）。', okLabel: '复制', run: async () => { const r = await post('/api/meta/migrate', { from, to }); showBanner(r.ok ? '已开始复制元数据到新目录' : '复制失败：' + (r.error || '')) } })}
          />
          </>
        )}

        {page === 'logs' && (
          <Panel className="p-4">
            <div className="mb-2 text-sm font-semibold">应用日志</div>
            <pre className="max-h-[60vh] overflow-auto whitespace-pre-wrap text-[11px] leading-5 opacity-80">{logs.join('\n') || '暂无日志'}</pre>
          </Panel>
        )}
        {page === 'help' && (
          <Panel className="p-5 text-sm leading-7">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 className="text-lg font-bold tracking-[-0.01em]">帮助与项目信息</h2>
                <p className="mt-1 text-xs text-[color:var(--text-3)]">
                  {about?.version ? 'Anifin v' + about.version + ' · ' : ''}
                  {about?.project?.package || 'cloud.lazycat.app.anifin'}
                </p>
              </div>
              <button type="button" className="onboarding-primary" onClick={() => setOnboardingOpen(true)}>
                重新打开入门指南
              </button>
            </div>

            <section className="mt-4 rounded-[16px] border border-[color:var(--hairline)] bg-black/[0.02] p-4 dark:bg-white/[0.03]">
              <h3 className="mb-1 text-[15px] font-semibold">项目介绍</h3>
              <p className="opacity-85">
                {about?.project?.description || 'Anifin 是运行在懒猫微服上的媒体追番管理工具：内置季度番剧元数据与媒体库浏览，支持 115 离线下载、夸克挂载、本地下载与自动追番入库，并集成内置媒体服务与小龙猫联动。连接小龙猫并登录 GitHub 后，可让小龙猫代为提交问题反馈、数据纠错与代码 PR。'}
              </p>
              <div className="mt-3 flex flex-wrap gap-2 text-[13px]">
                <a className="rounded-full border border-[color:var(--hairline)] bg-[color:var(--surface)]/60 px-3 py-1.5 transition-colors hover:bg-black/[0.05] dark:hover:bg-white/[0.08]"
                  href={about?.project?.repo || '#'} target="_blank" rel="noreferrer">
                  项目地址 · GitHub ↗
                </a>
                <a className="rounded-full border border-[color:var(--hairline)] bg-[color:var(--surface)]/60 px-3 py-1.5 transition-colors hover:bg-black/[0.05] dark:hover:bg-white/[0.08]"
                  href={about?.project?.meta_repo || '#'} target="_blank" rel="noreferrer">
                  元数据仓库 anifin-meta ↗
                </a>
                <a className="rounded-full border border-[color:var(--hairline)] bg-[color:var(--surface)]/60 px-3 py-1.5 transition-colors hover:bg-black/[0.05] dark:hover:bg-white/[0.08]"
                  href={about?.project?.releases || '#'} target="_blank" rel="noreferrer">
                  版本发布 ↗
                </a>
                <a className="rounded-full border border-[color:var(--hairline)] bg-[color:var(--surface)]/60 px-3 py-1.5 transition-colors hover:bg-black/[0.05] dark:hover:bg-white/[0.08]"
                  href={about?.project?.issues || '#'} target="_blank" rel="noreferrer">
                  问题反馈 ↗
                </a>
              </div>
            </section>

            <section className="mt-4 rounded-[16px] border border-[color:var(--hairline)] bg-black/[0.02] p-4 dark:bg-white/[0.03]">
              <div className="flex items-baseline justify-between gap-3">
                <h3 className="text-[15px] font-semibold">项目成绩</h3>
                <span className="text-xs text-[color:var(--text-3)]">内置元数据与整理成果</span>
              </div>
              <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3">
                {([
                  ['收录作品', about?.stats?.works, '部'],
                  ['收录分集', about?.stats?.episodes, '集'],
                  ['收录季度', about?.stats?.quarters, '季'],
                  ['覆盖作品声优', about?.stats?.cast_works, '部'],
                  ['演职员记录', about?.stats?.cast_records, '条'],
                  ['声优头像', about?.stats?.avatars, '张'],
                ] as [string, any, string][]).map(([label, value, unit]) => (
                  <div key={label} className="rounded-[12px] border border-[color:var(--hairline)] bg-[color:var(--surface)]/55 px-3 py-2.5">
                    <div className="text-[11px] text-[color:var(--text-3)]">{label}</div>
                    <div className="mt-0.5 text-[20px] font-semibold leading-7 tracking-[-0.02em]">
                      {value == null ? '—' : Number(value).toLocaleString()}
                      <span className="ml-1 text-xs font-normal opacity-60">{unit}</span>
                    </div>
                  </div>
                ))}
              </div>
            </section>

            <section className="mt-4 rounded-[16px] border border-[color:var(--hairline)] bg-black/[0.02] p-4 dark:bg-white/[0.03]">
              <h3 className="mb-1 text-[15px] font-semibold">使用帮助</h3>
              <p>Anifin 是懒猫微服上的追番管家：媒体库浏览、季度筛选、追番、115 离线下载、懒猫下载器和小龙猫联动。</p>
              <p className="mt-1 opacity-80">在首页点季度选择切换季度；点海报进详情；「开始追番」后引擎会定时检查新集。</p>
              <p className="mt-1 opacity-80">在媒体客户端收藏元数据作品即可触发追番。用户库扫描到对应作品后，收藏会转移到用户库。</p>
            </section>

            <JellyfinPlayerGuide onOpenSettings={() => { goPage('settings'); scrollToSetting('set-jellyfin') }} />

            <section className="mt-4 rounded-[16px] border border-[color:var(--hairline)] bg-black/[0.02] p-4 dark:bg-white/[0.03]">
              <h3 className="mb-1 text-[15px] font-semibold">致谢与许可</h3>
              <p className="opacity-80">应用代码采用 MIT 许可。前端界面使用 Liquid Glass 控件库（bilalgursen/liquid-glass，MIT），支持明暗主题与液态玻璃外观。元数据来自 Bangumi、TMDB、AniList 等公开来源，详见项目仓库的 NOTICE 与 REUSE 声明。</p>
              <div className="mt-2 flex flex-wrap gap-2 text-xs text-[color:var(--text-3)]">
                {((about?.credits || []) as Any[]).map((c: Any) => (
                  <span key={c.name} className="rounded-full border border-[color:var(--hairline)] px-2.5 py-1">{c.name} · {c.detail}</span>
                ))}
              </div>
            </section>
          </Panel>
        )}
        {page === 'about' && (
          <Panel className="p-5 text-sm leading-7">
            <h2 className="mb-2 text-lg font-bold tracking-[-0.01em]">关于 Anifin</h2>
            <p>版本 {about?.version || '1.0'} · 懒猫应用 {about?.project?.package || 'cloud.lazycat.app.anifin'}</p>
            <p className="mt-2">项目地址：<a className="underline decoration-current/30 underline-offset-2" href={about?.project?.repo || '#'} target="_blank" rel="noreferrer">{about?.project?.repo || 'GitHub'}</a></p>
            <p className="mt-2 text-[color:var(--text-3)]">前端使用 Liquid Glass 控件库（bilalgursen/liquid-glass，MIT）。</p>
            <JellyfinPlayerGuide onOpenSettings={() => { goPage('settings'); scrollToSetting('set-jellyfin') }} />
            <section className="mt-4 border-t border-current/10 pt-3">
              <h3 className="font-semibold">v{about?.current_changelog?.version || about?.version || ''} 更新内容</h3>
              {about?.current_changelog?.changes?.length ? <ul className="mt-1 list-inside list-disc text-[color:var(--text-2)]">{about.current_changelog.changes.map((line: string, i: number) => <li key={i}>{line}</li>)}</ul> : <p className="text-[color:var(--text-3)]">当前版本暂无已登记的中文变更说明。</p>}
              {(about?.changelog_history || []).length > 1 && <details className="mt-2" open={changelogHistoryOpen} onToggle={(e) => setChangelogHistoryOpen((e.currentTarget as HTMLDetailsElement).open)}><summary className="cursor-pointer text-[color:var(--accent)]">查看历史版本</summary><div className="mt-2 space-y-2">{about.changelog_history.filter((x: Any) => String(x.version) !== String(about?.current_changelog?.version)).map((entry: Any) => <div key={entry.version}><strong>v{entry.version}{entry.date ? ' · ' + entry.date : ''}</strong><ul className="list-inside list-disc">{(entry.changes || []).map((line: string, i: number) => <li key={i}>{line}</li>)}</ul></div>)}</div></details>}
            </section>
          </Panel>
        )}
        </div>
      </main>

      {releaseNotice && about?.current_changelog && !onboardingOpen && (
        <div className="fixed inset-0 z-[1300] flex items-center justify-center bg-black/55 p-4" onClick={closeReleaseNotice}>
          <section role="dialog" aria-modal="true" aria-label="版本更新说明" className="max-h-[80vh] w-full max-w-lg overflow-auto rounded-2xl border border-current/10 bg-[var(--surface)] p-5 shadow-2xl" onClick={(e) => e.stopPropagation()}>
            <h2 className="text-lg font-bold">Anifin v{about.current_changelog.version} 更新内容</h2>
            {about.current_changelog.date && <p className="text-xs text-[color:var(--text-3)]">{about.current_changelog.date}</p>}
            <ul className="mt-3 list-inside list-disc text-sm leading-7">{(about.current_changelog.changes || []).map((line: string, i: number) => <li key={i}>{line}</li>)}</ul>
            <div className="mt-4 flex justify-end"><Btn onClick={closeReleaseNotice}>知道了</Btn></div>
          </section>
        </div>
      )}

      <div className="fixed inset-x-0 bottom-0 z-40 flex justify-center px-3" style={{ paddingBottom: 'calc(12px + env(safe-area-inset-bottom, 0px))' }}>
        <div className="dockglass relative flex items-center justify-center rounded-full p-1.5" onClickCapture={(e: Any) => { if (page !== 'detail') return; const t = e.target as Any; const box = (t && t.closest && (t.closest('[role=radio],button,[role=tab],label') || t)) as Any; const txt = String((box && (box.innerText || box.textContent)) || ''); if (/首页/.test(txt)) { e.stopPropagation(); goPage('home'); setTimeout(() => goPage('home'), 0) } }}>
          <GlassTabs
            aria-label="主导航"
            size="lg"
            className="!bg-transparent max-w-full [&_[role=radio]]:!h-11 [&_[role=radio]]:!px-2 [&_[role=radio]]:!gap-1 [&_[role=radio]]:!text-[11px] [&_svg]:!size-6"
            highlightClassName="bg-white/90 dark:bg-white/[0.18]"
            value={(page === 'detail' ? '__detail' : (tabs.some((t) => t.value === page) ? page : '__other')) as Any}
            onValueChange={(v) => goPage(v)}
            options={tabs.map((t) => ({ value: t.value, label: t.label, icon: t.icon }))}
          />
        </div>
      </div>

      {videoPopup && (
        <div className="fixed inset-0 z-[1200] flex items-center justify-center bg-black/45 p-3" onClick={() => setVideoPopup(null)}>
          <div role="dialog" aria-modal="true" aria-label="本集视频信息"
            className="max-h-[85vh] w-full max-w-2xl overflow-auto rounded-2xl border border-[color:var(--hairline)] bg-[color:var(--surface)] p-4 text-[color:var(--fg)] shadow-[0_18px_48px_rgba(0,0,0,.28)]"
            onClick={(e) => e.stopPropagation()}>
            <div className="mb-3 flex items-center justify-between gap-2">
              <h2 className="text-base font-semibold">S{String(videoPopup.season || 1).padStart(2, '0')}E{String(videoPopup.ep || 0).padStart(2, '0')} 视频信息</h2>
              <button type="button" className="rounded-xl border border-current/20 px-3 py-1.5 text-xs" onClick={() => setVideoPopup(null)}>关闭</button>
            </div>
            <div className="mb-3 flex flex-wrap items-center gap-2 rounded-xl bg-current/[0.04] px-3 py-2 text-xs">
              <button type="button" disabled={episodeVerifyStatus && episodeVerifyStatus.state === 'in_progress'}
                className="rounded-full bg-[var(--accent)] px-3 py-1.5 font-semibold text-white disabled:opacity-50"
                onClick={async () => {
                  const r = await post('/api/work/verify_episode', { id: cur && cur.id, season: videoPopup.season, ep: videoPopup.ep })
                  if (r && r.ok) {
                    setEpisodeVerifyStatus(r.status || { state: 'in_progress', updated_at: Date.now() / 1000 })
                    setEpisodeVerifyPollKey((x) => x + 1)
                  } else setEpisodeVerifyStatus({ state: 'failed', updated_at: Date.now() / 1000 })
                }}>{episodeVerifyStatus && episodeVerifyStatus.state === 'in_progress' ? '核验进行中…' : '核验本集'}</button>
              <span>{({ in_progress: '进行中', success: '成功', failed: '失败', missing: '缺失' } as Any)[episodeVerifyStatus && episodeVerifyStatus.state || 'missing'] || '缺失'}</span>
              {episodeVerifyStatus && episodeVerifyStatus.updated_at && <span className="text-[color:var(--text-3)]">{new Date(Number(episodeVerifyStatus.updated_at) * 1000).toLocaleString()}</span>}
            </div>
            <div className="overflow-x-auto">
              <table className="w-full table-fixed border-collapse text-left text-xs">
                <colgroup><col style={{ width: '38%' }} /><col style={{ width: '62%' }} /></colgroup>
                <thead>
                  <tr className="border-b border-current/10 text-[color:var(--text-3)]">
                    <th className="py-1.5 pr-3 font-medium">来源</th>
                    <th className="py-1.5 font-medium">视频文件</th>
                  </tr>
                </thead>
                <tbody>
                  {(!videoPopup.videos || !videoPopup.videos.length) && (
                    <tr><td colSpan={2} className="py-4 text-center text-[color:var(--text-3)]">
                      <div>该集暂无已下载的视频</div>
                      <button type="button" className="mt-2 rounded-full bg-[var(--accent)] px-3 py-1.5 text-xs font-semibold text-white"
                        onClick={async () => {
                          showDownloadPlaceholder(String(cur && cur.id || ''), Number(videoPopup.season || 1), Number(videoPopup.ep || 0))
                          try {
                            const r = await post('/api/work/download_episode', { id: cur && cur.id, season: videoPopup.season, ep: videoPopup.ep })
                            showBanner(r.ok ? (r.message || (r.already ? '该集已有视频' : '已开始下载本期视频')) : ('下载失败：' + (r.error || '请求失败')))
                            if (!r.ok) failDownloadPlaceholder(String(cur && cur.id || ''), Number(videoPopup.season || 1), Number(videoPopup.ep || 0), r.error || '请求失败')
                            if (r.ok) { setVideoPopup(null); refreshDownloads() }
                          } catch (e) {
                            failDownloadPlaceholder(String(cur && cur.id || ''), Number(videoPopup.season || 1), Number(videoPopup.ep || 0), '请求失败')
                            showBanner('下载失败：请求失败')
                          }
                        }}>下载本期视频</button>
                    </td></tr>
                  )}
                  {(videoPopup.videos || []).map((v: Any, i: number) => (
                    <tr key={i} className="border-b border-current/5 align-top last:border-b-0">
                      <td className="whitespace-normal break-words py-1.5 pr-3 align-top">{v.source_label
                        ? (sourceLinkUrl(v.source_label, v.source_page_url)
                          ? <a href={sourceLinkUrl(v.source_label, v.source_page_url)} target="_blank" rel="noreferrer" className="break-words text-[var(--accent)] underline underline-offset-2">{v.source_label}</a>
                          : <span className="break-words">{v.source_label}</span>)
                        : '—'}</td>
                      <td className="whitespace-normal break-all py-1.5 text-[color:var(--text-3)]">{v.path || v.name
                        ? <button type="button" className="break-all text-left text-[var(--accent)] underline underline-offset-2" onClick={() => { setVideoPopup(null); openStorageDir(videoDirOf(v.path || v.name)) }}>{v.path || v.name}</button>
                        : '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
      {communityWork && (communityWork.communityMode === 'pr'
        ? <ContributionDialog work={communityWork} onClose={() => setCommunityWork(null)} onConnect={() => {
            setCommunityWork(null); goPage('settings'); scrollToSetting('set-community')
          }} />
        : <ReportIssueDialog work={communityWork} onClose={() => setCommunityWork(null)} onConnect={() => {
            setCommunityWork(null); goPage('settings'); scrollToSetting('set-community')
          }} />)}
      {searchOpen && (
        <div className="fixed inset-0 z-[70] bg-black/35" onClick={() => setSearchOpen(false)}>
          <div className="mx-auto flex w-full max-w-[720px] flex-col px-4" style={{ paddingTop: 'calc(8px + env(safe-area-inset-top, 0px))' }} onClick={(e) => e.stopPropagation()}>
            <div className="gbtn flex h-12 items-center gap-2 rounded-full px-4">
              <span className="shrink-0 opacity-70 [&_svg]:size-[18px]">{I.search}</span>
              <input
                autoFocus
                aria-label="搜索番剧"
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
                placeholder={searchScope === 'follow' ? '搜索追番列表…' : searchScope === 'downloads' ? '搜索下载任务与历史…' : searchScope === 'storage' ? '搜索存储挂载…' : searchScope === 'settings' ? '搜索设置项…' : '搜索番剧：标题 / 拼音 / 首字母 / 简介'}
                className="min-w-0 flex-1 bg-transparent text-[16px] outline-none placeholder:text-[color:var(--text-3)]"
                style={{ color: 'inherit' }}
              />
              {searchQ && <button aria-label="清空搜索" className="shrink-0 rounded-full px-2 py-1 text-xs text-[color:var(--text-3)]" onClick={() => setSearchQ('')}>清空</button>}
              <button aria-label="取消搜索" className="shrink-0 text-sm font-medium" onClick={() => setSearchOpen(false)}>取消</button>
            </div>
            <div className="mt-2 max-h-[calc(100dvh-150px-env(safe-area-inset-top,0px))] overflow-y-auto overscroll-contain rounded-[18px] border border-[color:var(--hairline)] bg-[color:var(--surface)] p-1 shadow-[0_18px_48px_rgba(0,0,0,.28)]">
              {!searchQ.trim() && (
                <div className="p-5 text-center text-sm text-[color:var(--text-3)]">
                  {searchScope === 'library' ? '输入标题、拼音、首字母或简介关键词' : searchScope === 'follow' ? '输入关键词搜索追番列表' : searchScope === 'downloads' ? '输入关键词搜索下载任务与历史' : searchScope === 'storage' ? '输入关键词搜索存储挂载' : '输入关键词搜索设置项'}
                </div>
              )}
              {searchQ.trim() && searchScope === 'library' && libraryPartial && searchIndexLoading && !searchIndex.length && (
                <div className="p-5 text-center text-sm text-[color:var(--text-3)]">正在加载搜索索引…</div>
              )}
              {searchQ.trim() && !(searchScope === 'library' && libraryPartial && searchIndexLoading && !searchIndex.length) && searchResults.length === 0 && (
                <div className="p-5 text-center text-sm text-[color:var(--text-3)]">没有匹配结果</div>
              )}
              {searchScope === 'library' && (searchResults as Any[]).map((w) => (
                <button
                  key={w.id}
                  className="flex w-full items-center gap-3 rounded-[12px] p-2 text-left hover:bg-black/[0.04] active:bg-black/[0.06] dark:hover:bg-white/[0.06]"
                  onClick={() => { setSearchOpen(false); openDetail(w.id) }}
                >
                  <span className="block h-14 w-10 shrink-0 overflow-hidden rounded-md bg-black/5">
                    {w.has_poster ? <img src={posterUrl(w)} alt="" className="size-full object-cover" /> : null}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block whitespace-normal break-words text-[15px] font-semibold leading-snug">{w.title}</span>
                    <span className="block truncate text-xs text-[color:var(--text-3)]">
                      {[w.year, shortQuarter(quarterOf(w)), (parseInt(w.episodes, 10) || 0) > 0 ? w.episodes + ' 集' : '', parseFloat(w.rating) > 0 ? '★ ' + w.rating : ''].filter(Boolean).join(' · ')}
                    </span>
                  </span>
                </button>
              ))}
              {searchScope === 'follow' && (searchResults as Any[]).map((f) => {
                const w: Any = works.find((x) => String(x.id) === String(f.id)) || { id: f.id, title: f.name || f.id }
                return (
                  <button key={f.id} className="flex w-full items-center gap-3 rounded-[12px] p-2 text-left hover:bg-black/[0.04] active:bg-black/[0.06] dark:hover:bg-white/[0.06]" onClick={() => { setSearchOpen(false); openDetail(String(f.id)) }}>
                    <span className="block h-14 w-10 shrink-0 overflow-hidden rounded-md bg-black/5">{w.has_poster ? <img src={posterUrl(w)} alt="" className="size-full object-cover" /> : null}</span>
                    <span className="min-w-0 flex-1">
                      <span className="block whitespace-normal break-words text-[15px] font-semibold leading-snug">{w.title}</span>
                      <span className="block truncate text-xs text-[color:var(--text-3)]">{(f.channels || []).join(' / ') || '默认渠道'}</span>
                    </span>
                  </button>
                )
              })}
              {searchScope === 'downloads' && (searchResults as Any[]).map((r, i) => (
                <button key={i} className="flex w-full items-center gap-3 rounded-[12px] p-2.5 text-left hover:bg-black/[0.04] dark:hover:bg-white/[0.06]" onClick={() => { setSearchOpen(false); if (r.work) openDetail(String(r.work)) }}>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[15px] font-semibold">{r.title || r.name || r.work_name || '未命名'} {r.ep ? '· 第' + r.ep + '集' : ''}</span>
                    <span className="block truncate text-xs text-[color:var(--text-3)]">{[r._kind, r.status, r.work_name, r.title && r.ep ? '' : r.name].filter(Boolean).join(' · ')}</span>
                  </span>
                </button>
              ))}
              {searchScope === 'storage' && (searchResults as Any[]).map((m) => (
                <button key={m.id} className="flex w-full items-center gap-3 rounded-[12px] p-2.5 text-left hover:bg-black/[0.04] dark:hover:bg-white/[0.06]" onClick={() => { setSearchOpen(false); goPage('storage') }}>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[15px] font-semibold">{m.name}</span>
                    <span className="block truncate text-xs text-[color:var(--text-3)]">{m.type}{m.root ? ' · ' + m.root : ''}</span>
                  </span>
                </button>
              ))}
              {searchScope === 'settings' && (searchResults as Any[]).map((it) => (
                <button key={it.id} className="flex w-full items-center gap-3 rounded-[12px] p-2.5 text-left hover:bg-black/[0.04] dark:hover:bg-white/[0.06]" onClick={() => { setSearchOpen(false); scrollToSetting(it.id) }}>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[15px] font-semibold">{it.label}</span>
                    <span className="block truncate text-xs text-[color:var(--text-3)]">{it.keys.split(' ').slice(0, 6).join(' · ')}</span>
                  </span>
                </button>
              ))}
            </div>
          </div>
        </div>
      )}

      {ctx && (
        <>
          <div className="fixed inset-0 z-[60]" onClick={closeCtx} onContextMenu={(e) => { e.preventDefault(); closeCtx() }} onTouchStart={closeCtx} />
          <div className="fixed z-[61] w-[178px] overflow-hidden rounded-[16px] border border-[color:var(--hairline)] bg-[color:var(--surface)] p-1 shadow-[0_14px_36px_rgba(0,0,0,.22)]" style={{ left: ctx.x, top: ctx.y }}>
            {([
              ['查看详情', () => openDetail(ctx.w.id)],
              ...(follow.some(f => String(f.id) === String(ctx.w.id))
                ? [['扫描片头片尾', scanSegments], ['移除追番', () => removeFollow(ctx.w.id)]]
                : [['开始追番…', () => openChannel(ctx.w)]]),
              ...(ctx.w && ctx.w.local === false ? [['忽略内置番剧（不再显示）', () => post('/api/builtin/ignore', { id: ctx.w.id, ignore: true }).then(() => { showBanner('已忽略《' + (ctx.w.title || ctx.w.id) + '》'); setRecs([]); loadLibrary(true); loadRecs() })]] : []),
            ] as Any[]).map((it) => (
              <button key={it[0]} className="block w-full rounded-[10px] px-3 py-2.5 text-left text-sm text-[color:var(--fg,#161d2b)] hover:bg-black/[0.05] active:bg-black/[0.08] dark:text-white dark:hover:bg-white/[0.08]" onClick={() => { closeCtx(); it[1]() }}>{it[0]}</button>
            ))}
          </div>
        </>
      )}

      <GlassDialog open={chOpen} onOpenChange={closeChannelDialog}>
        <GlassDialogContent initialFocus="content" className="!max-h-[78dvh] flex-col">
          <GlassDialogTitle>开始追番</GlassDialogTitle>
          <GlassDialogDescription>{chTarget ? chTarget.title : ''}</GlassDialogDescription>
          <div className="mt-3 flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto pr-1 [&>*]:shrink-0">
            {(() => {
              const t = srcRefresh && chTarget && String(srcRefresh.work_id) === String(chTarget.id) ? srcRefresh : null
              if (!t) return null
              const errs = (t.errors || []).filter(Boolean)
              return <div role="status" aria-live="polite" className="rounded-xl border border-current/10 bg-current/[0.03] px-3 py-2 text-xs leading-5">
                {t.running ? (
                  <div>{t.total ? `正在刷新来源 ${Number(t.done || 0)}/${Number(t.total || 0)}` : '正在刷新来源'}{t.current ? (' · 当前：' + t.current) : ''}</div>
                ) : t.status === 'failed' ? (
                  <div className="text-red-500">失败原因：{t.error || errs[0] || '未知错误'}</div>
                ) : (
                  <div>已更新 {Number(t.updated || 0)} 条{errs.length ? (' · 失败原因：' + errs.slice(0, 2).join('；')) : ''}</div>
                )}
                {t.running && errs.length > 0 && <div className="mt-0.5 text-[color:var(--text-3)]">失败原因：{errs.slice(0, 2).join('；')}</div>}
              </div>
            })()}
            <div className="text-xs font-semibold text-[color:var(--text-3)]">推荐搜索渠道（单选；优先完整集数，其次按选源分排序）</div>
            {channelLoading && <div role="status" className="text-sm opacity-70">正在加载本地来源…</div>}
            {chFollowError && <div role="alert" className="rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-600 dark:text-red-400">{chFollowError}</div>}
            {channelError && <div role="alert" className="text-sm text-red-500">{channelError} <button type="button" className="underline" onClick={() => loadChannelOptions(undefined, undefined, true)}>重试</button></div>}
            {(() => {
              const recChannel = bestFollowChannel(channelOptions)
              const active = channelOptions.find((c: Any) => chSel.includes(c.id)) || recChannel || channelOptions.find((c: Any) => c.available) || channelOptions[0]
              const recGroup = active ? bestChannelGroup(active) : null
              const shortName = (n: Any) => String(n || '').replace(/（[^）]*）\s*$/, '')
              return <>
                <select aria-label="搜索推荐渠道" className="gbtn h-10 w-full rounded-xl px-3 text-sm font-semibold outline-none"
                  value={active ? active.id : ''} onChange={(e: Any) => {
                    const v = e.target.value
                    setChSel([v])
                    const ch = channelOptions.find((x: Any) => x.id === v)
                    const bestG = ch ? bestChannelGroup(ch) : null
                    setChGroup(bestG ? channelGroupKey(bestG) : '')
                  }}>
                  {channelOptions.map((c: Any) => {
                    const uniqueGroups = Array.from(new Set((c.groups || []).map((g: Any) => channelGroupName(g)).filter(Boolean)))
                    const localCount = uniqueGroups.reduce((n: number, group: string) => n + localCountForGroup(chLocalEpisodes, group), 0)
                    return <option key={c.id} value={c.id} disabled={!c.available}>{shortName(c.name)}{localCount ? '（本地已有 ' + localCount + ' 集）' : ''}{recChannel && c.id === recChannel.id ? '（推荐）' : ''}{!c.available ? '（不可用）' : ''}</option>
                  })}
                </select>
                {active && (
                  <div className="flex flex-col gap-1.5">
                    <div className="text-xs leading-4 text-[color:var(--text-3)]">
                      {active.note || ''}
                      {recChannel && active.id === recChannel.id ? <span className="ml-1 rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400">推荐</span> : null}
                    </div>
                    {(active.groups || []).length > 0 ? (active.groups || []).map((g: Any) => {
                      const gsel = chGroup === channelGroupKey(g)
                      const gRec = !!(recGroup && channelGroupKey(recGroup) === channelGroupKey(g))
                      const groupLocalCount = g.up ? 0 : localCountForGroup(chLocalEpisodes, channelGroupName(g))
                      return <button key={channelGroupKey(g)} type="button" onClick={() => { setChSel([active.id]); setChGroup(channelGroupKey(g)) }}
                        className={'flex items-center gap-1.5 rounded-xl border px-2.5 py-2 text-left text-xs transition-colors ' + (gsel ? 'border-[var(--accent)] bg-[var(--accent)]/10' : 'border-current/15 bg-current/[0.04]')}>
                        <span className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
                          <span className="min-w-0 truncate font-medium" title={g.name}>{g.name || '未命名字幕组'}</span>
                          {g.up && <span className="rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-semibold leading-none">UP主：{g.up}</span>}
                          {gRec && <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-emerald-600 dark:text-emerald-400">推荐</span>}
                          {groupLocalCount > 0 && <span title="该字幕组的本地视频已存在" className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-emerald-600 dark:text-emerald-400">本地已有 {groupLocalCount} 集</span>}
                          {g.res && <span className="rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-semibold leading-none">{g.res}</span>}
                          {!!g.bit && <span className="rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-semibold leading-none">{g.bit}bit</span>}
                          {g.hdr && <span className="rounded bg-[var(--accent)]/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-[var(--accent)]">HDR</span>}
                          {g.codec && <span className="rounded bg-current/10 px-1.5 py-0.5 text-[10px] font-semibold leading-none">{g.codec}</span>}
                          {Number(active.target_eps || active.expected_eps || 0) > 0 && (g.count || 0) < Number(active.target_eps || active.expected_eps) && <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-amber-600 dark:text-amber-400">缺 {Number(active.target_eps || active.expected_eps) - (g.count || 0)} 集</span>}
                        </span>
                        <span className="shrink-0 text-[10px] text-[color:var(--text-3)]">{g.count} 个</span>
                        <span className="shrink-0 rounded-full bg-[var(--accent)]/15 px-1.5 py-0.5 text-[10px] font-semibold tabular-nums text-[var(--accent)]">选源分 {g.score}</span>
                      </button>
                    }) : (
                      <div className="rounded-xl border border-current/10 px-3 py-2 text-xs text-[color:var(--text-3)]">该平台暂无字幕组分集记录</div>
                    )}
                  </div>
                )}
              </>
            })()}
            <div className="mt-2 rounded-xl border border-current/10 px-3 py-2 text-xs leading-5 text-[color:var(--text-3)]">
              总集数 &lt; {followHistoryThreshold(cfg)} 集时自动下载已有历史；达到或超过 {followHistoryThreshold(cfg)} 集只追新集。追番后仍可在详情页点「补全所有视频」。
            </div>
          </div>
          <GlassDialogFooter>
            {chStarted ? (
              <GlassDialogClose>关闭</GlassDialogClose>
            ) : (
              <>
                <GlassDialogClose>取消</GlassDialogClose>
                <button type="button" className="onboarding-primary" disabled={!chSel.length || !(() => {
                  const c = channelOptions.find((x: Any) => x.id === chSel[0])
                  return !!(c && c.available)
                })()} onClick={startFollow}>开始追番</button>
              </>
            )}
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>

      <GlassDialog alert open={!!confirmDlg} onOpenChange={(o: boolean) => { if (!o) setConfirmDlg(null) }}>
        <GlassDialogContent>
          <GlassDialogTitle>{confirmDlg ? confirmDlg.title : ''}</GlassDialogTitle>
          <GlassDialogDescription>{confirmDlg ? confirmDlg.desc : ''}</GlassDialogDescription>
          <GlassDialogFooter>
            <GlassDialogClose>取消</GlassDialogClose>
            <GlassDialogClose variant="destructive" onClick={async () => { const run = confirmDlg && confirmDlg.run; setConfirmDlg(null); if (run) await run() }}>{confirmDlg ? (confirmDlg.okLabel || '删除') : '删除'}</GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>

      <GlassDialog open={!!recView} onOpenChange={(o: boolean) => { if (!o) setRecView(null) }}>
        <GlassDialogContent>
          <GlassDialogTitle>{recView && recView.work ? (recView.work.title || '小龙猫推荐') : '小龙猫推荐'}</GlassDialogTitle>
          <GlassDialogDescription>来自小龙猫推荐</GlassDialogDescription>
          <div className="mt-3 flex gap-3">
            <div className="h-36 w-24 shrink-0 overflow-hidden rounded-xl bg-white/5">
              {recView && recView.work && (recView.work.has_poster || recView.work.poster)
                ? <img src={posterUrl(recView.work)} alt="" className="size-full object-cover" />
                : <div className="flex size-full items-center justify-center text-2xl font-bold opacity-40">{String((recView && recView.work && recView.work.title) || '?').slice(0, 1)}</div>}
            </div>
            <div className="min-w-0 flex-1">
              <div className="text-xs font-semibold text-[color:var(--text-3)]">推荐理由</div>
              <div className="mt-1 whitespace-pre-wrap text-sm leading-6">{String((recView && recView.rec && recView.rec.reason) || '小龙猫没有留下推荐理由')}</div>
            </div>
          </div>
          <GlassDialogFooter>
            <GlassDialogClose>关闭</GlassDialogClose>
            <GlassDialogClose variant="destructive" onClick={async () => {
              const r = recView && recView.rec
              setRecView(null)
              if (!r) return
              const res = await post('/api/recommendations/remove', { id: r.id, work_id: r.work_id })
              if (res && res.ok) { showBanner('已移除这条小龙猫推荐'); loadRecs() } else showBanner('移除失败：' + ((res && res.error) || ''))
            }}>移除推荐</GlassDialogClose>
            <GlassDialogClose variant="solid" onClick={() => {
              const w = recView && recView.work
              setRecView(null)
              if (w && w.id) openDetail(w.id, seasonForQuarter(w, quarter))
            }}>查看作品详情</GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>

      <GlassDialog open={!!(qr && qr.open)} onOpenChange={(o: boolean) => {
        if (!o && qr && qr.kind === '115' && qr.uid) post('/api/115/qr/cancel', { uid: qr.uid }).catch(() => {})
        setQr((q: Any) => ({ ...(q || {}), open: o }))
      }}>
        <GlassDialogContent>
          <GlassDialogTitle>{(qr && qr.kind === '115') ? '115 扫码登录' : (qr && qr.kind === 'quark') ? '夸克扫码登录' : '哔哩哔哩扫码登录'}</GlassDialogTitle>
          <GlassDialogDescription>{(qr && qr.msg) || ''}</GlassDialogDescription>
          <div className="flex min-h-0 flex-col items-center gap-3 overflow-y-auto py-3">
            {qr && qr.img && <img src={qr.img} alt="二维码" className="size-52 rounded-2xl bg-white p-2 object-contain" />}
          </div>
          <GlassDialogFooter>
            <GlassDialogClose>关闭</GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>
    </div>
  )
}

const Field = ({ label, className = '', htmlFor, children }: Any) => (
  <div className={'flex min-w-0 flex-col gap-1 ' + className}>
    {htmlFor
      ? <label htmlFor={htmlFor} className="text-xs font-medium opacity-80">{label}</label>
      : <div className="text-xs font-medium opacity-80">{label}</div>}
    {children}
  </div>
)

const Row = ({ label, k, ph, f, set }: Any) => (
  <div className="flex min-w-0 flex-col gap-1">
    <div className="text-xs font-medium opacity-80">{label}</div>
    <input
      className={fieldCls}
      placeholder={ph || ''}
      value={f[k]}
      onChange={(e: Any) => set(k, e.target.value)}
    />
  </div>
)

function Acceleration({mounts}: Any) {
  const [enabled, setEnabled] = useState(false)
  const [minutes, setMinutes] = useState(10)
  const [order, setOrder] = useState<string[]>([])
  const [accounts, setAccounts] = useState<Any[]>([])
  const [msg, setMsg] = useState('')
  const [ready, setReady] = useState(false)
  useEffect(() => {
    let live = true
    api('/api/acceleration').then(r => {
      if (!live || !r?.ok) return
      setAccounts(r.accounts || [])
      setEnabled(!!r.settings?.enabled)
      setOrder((r.settings?.order || []).filter((id: string) => r.accounts?.some((m: Any) => m.id === id)))
      setMinutes(r.settings?.minutes || 10)
      setReady(true)
    })
    return () => { live = false }
  }, [mounts])
  const save = async () => {
    const r = await post('/api/acceleration', {enabled, minutes, order})
    setMsg(r?.ok ? '加速设置已保存' : r?.error || '保存失败')
  }
  return <div className="mb-4 space-y-2 border-b border-current/10 pb-4 text-sm">
    <Toggle label="本地下载停滞时尝试网盘加速" labelSide="left" checked={enabled} onChange={(v:boolean) => { setEnabled(v); setMsg('') }} />
    {enabled && <>
      <label className="flex items-center gap-2">连续<input className="w-16 rounded-lg bg-current/5 p-2" aria-label="停滞分钟数" type="number" min="1" max="1440" value={minutes} onChange={e => { setMinutes(Number(e.target.value)); setMsg('') }} />分钟无进度后尝试</label>
      <p className="text-xs leading-5 opacity-75">仅适用于你有权下载的资源。按勾选顺序将资源链接发送给所选 115 账号并消耗离线配额。115 离线下载的临时文件放在所选账号网盘根目录下的 Anifin-temp-随机目录；取回到本地视频目录后会自动清理该云端临时目录并暂停本地原任务。本地视频保存在「存储与下载」选择的视频目录中（已规范化任务按作品/季度/集数命名，否则为 任务ID前12位-原文件名）。</p>
      {!accounts.length && <p>请先登录 115 或添加支持离线下载的挂载。</p>}
      {accounts.map(m => <Checkbox key={m.id} checked={order.includes(m.id)} label={(order.includes(m.id) ? (order.indexOf(m.id)+1)+' · ' : '') + m.name}
        onChange={(v:boolean) => { setMsg(''); setOrder(prev => v ? [...prev,m.id] : prev.filter(id => id !== m.id)) }} />)}
    </>}
    <button type="button" className="onboarding-secondary" disabled={!ready || (enabled && !order.length)} onClick={save}>保存加速设置</button>
    <div role="status">{msg}</div>
  </div>
}

const drivePath = (path: string) => '/懒猫网盘' + (path === '/' ? '' : path)

function DirectoryField({ label, value, onSelect, drive = false }: Any) {
  const [fs, setFs] = useState<Any>({ open: false, path: '', dirs: [], up: '' })
  const [error, setError] = useState('')
  const display = (path: string) => drive ? drivePath(path) : path
  const blocked = (path: string) => !drive && (path === '/data/builtin_meta' || path.startsWith('/data/builtin_meta/'))
  const root = drive ? '/' : '/lzcapp/document'
  const browse = async (path: string, initial = false): Promise<void> => {
    setError('')
    try {
      const d = await api((drive ? '/api/mount/tree?id=lazycat&path=' : '/api/fs?path=') + encodeURIComponent(path))
      if (!d.ok) {
        if (initial && path !== root) return browse(root)
        setError(d.error || '无法打开目录')
        return
      }
      setFs(drive ? {
        open: true, path, dirs: (d.items || []).map((item: Any) => item.name),
        up: path === '/' ? '' : path.slice(0, path.lastIndexOf('/')) || '/',
      } : { open: true, path: d.path, dirs: d.dirs || [], up: d.up || '' })
    } catch { setError('无法读取目录，请重试') }
  }
  return (
    <div className="flex min-w-0 flex-col gap-1" role="group" aria-label={label}>
      <div className="text-xs font-medium opacity-80">{label}</div>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          {drive ? <button type="button" className={fieldCls + ' !h-auto min-h-11 break-all text-left'} onClick={() => browse(value || root, true)}>{value ? display(value) : '请选择目录'}</button>
            : <Inp value={value} onValueChange={onSelect} clearable={false} />}
        </div>
        <Btn size="sm" onClick={() => browse(value || root, true)}>选择…</Btn>
      </div>
      {error && !fs.open && <div role="alert">{error}</div>}
      <GlassDialog open={!!fs.open} onOpenChange={(o: boolean) => setFs((x: Any) => ({ ...x, open: o }))}>
        <GlassDialogContent>
          <GlassDialogTitle>选择{label}</GlassDialogTitle>
          <GlassDialogDescription className="break-all">{display(fs.path)}</GlassDialogDescription>
          <div className="mt-2 flex min-h-0 flex-col gap-1 overflow-y-auto">
            {fs.up ? (
              <button className="flex items-center gap-2 rounded-xl px-3 py-2 text-left text-sm active:bg-current/10" onClick={() => browse(fs.up)}><svg viewBox="0 0 24 24" className="size-4" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg>上一级</button>
            ) : null}
            {(fs.dirs || []).map((n: string) => {
              const np = (fs.path.replace(/\/$/, '') + '/' + n)
              const forbidden = blocked(np)
              return (
                <button key={n} disabled={forbidden} className={'rounded-xl px-3 py-2 text-left text-sm ' + (forbidden ? 'cursor-not-allowed opacity-40' : 'active:bg-current/10')} onClick={() => browse(np)}>{n}{forbidden ? '（内置只读，不可选）' : ''}</button>
              )
            })}
            {!(fs.dirs || []).length && <div className="py-2 text-xs text-[color:var(--text-3)]">（无子目录）</div>}
          </div>
          {error && <div role="alert">{error}</div>}
          <GlassDialogFooter>
            <GlassDialogClose>取消</GlassDialogClose>
            <GlassDialogClose variant="solid" disabled={blocked(fs.path)} onClick={() => onSelect(fs.path)}>使用此目录</GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>
    </div>
  )
}

function VideoTarget({ cfg, setCfg, fallback = false }: Any) {
  const current = fallback ? cfg.video_fallback_target : cfg.video_target
  const [path, setPath] = useState(current?.virtual || (current?.path ? drivePath(current.path) : ''))
  const [open, setOpen] = useState(false)
  const [folder, setFolder] = useState('/')
  const [items, setItems] = useState<Any[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [creating, setCreating] = useState(false)
  const [newName, setNewName] = useState('')
  const browse = async (p: string) => {
    setError('')
    const r = await api('/api/video-tree?path=' + encodeURIComponent(p))
    if (!r.ok) { setError(r.error || '无法读取目录'); return }
    setFolder(p); setItems(r.items || []); setOpen(true); setCreating(false); setNewName('')
  }
  const createFolder = async () => {
    if (!newName.trim()) return
    setBusy(true); setError('')
    try {
      const r = await post('/api/video-directory/create', { path: folder, name: newName.trim() })
      if (!r.ok) { setError(r.error || '创建失败'); return }
      await browse(r.path)
    } catch { setError('创建目录失败') }
    finally { setBusy(false) }
  }
  const save = async () => {
    setBusy(true); setError('')
    try {
      const r = await post('/api/video-target', {virtual:path, fallback: !!fallback})
      if (!r.ok) { setError(r.error || '保存失败'); return }
      setCfg((c: Any) => ({...c, [fallback ? 'video_fallback_target' : 'video_target']: r.target}))
      showBanner(fallback ? '备用视频存储目录已保存' : '视频存储目录已保存')
    } catch { setError('连接失败') }
    finally { setBusy(false) }
  }
  const clearFallback = async () => {
    setBusy(true); setError('')
    try {
      const r = await post('/api/video-target', {fallback: true, virtual: ''})
      if (!r.ok) { setError(r.error || '清除失败'); return }
      setCfg((c: Any) => ({...c, video_fallback_target: null}))
      setPath('')
      showBanner('备用视频存储目录已清除')
    } catch { setError('连接失败') }
    finally { setBusy(false) }
  }
  return <div className="mb-4 space-y-2 border-b border-current/10 pb-4 text-sm">
    <DirectoryFieldVirtual label={fallback ? '备用视频存储目录（可选）' : '视频存储目录'} value={path} onOpen={() => browse('/')} />
    <p className="text-xs opacity-75">{fallback ? '主用目录连不上或下载失败时自动回退到这里；留空表示不启用备用目录。' : '从应用虚拟目录树选择存储位置。懒猫网盘需要安装懒猫下载器；115 / 夸克挂载支持离线下载到所选目录。'}</p>
    <div className="flex flex-wrap gap-2">
      <Btn disabled={!path || busy} onClick={save}>{fallback ? '检查并保存备用目录' : '检查并保存视频目录'}</Btn>
      {fallback && current && <Btn disabled={busy} onClick={clearFallback}>清除备用目录</Btn>}
    </div>
    {error && !open && <div role="alert">{error}</div>}
    <GlassDialog open={open} onOpenChange={setOpen}>
      <GlassDialogContent>
        <GlassDialogTitle>选择视频存储目录</GlassDialogTitle>
        <GlassDialogDescription className="break-all">{folder}</GlassDialogDescription>
        <div className="flex min-h-0 flex-col gap-1 overflow-y-auto">
          {folder !== '/' && <Btn onClick={() => browse(folder.slice(0, folder.lastIndexOf('/')) || '/')}>上一级</Btn>}
          {items.map(it => <button key={it.path} className="rounded-xl px-3 py-2 text-left hover:bg-current/10" onClick={() => browse(it.path)}>{it.name}</button>)}
        </div>
        {folder !== '/' && (creating ? <div className="flex flex-wrap gap-2">
          <input aria-label="新目录名称" className={fieldCls} value={newName} onChange={e => setNewName(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') createFolder() }} placeholder="输入目录名称" />
          <Btn disabled={busy || !newName.trim()} onClick={createFolder}>创建并进入</Btn>
          <Btn onClick={() => { setCreating(false); setError('') }}>取消新建</Btn>
        </div> : <Btn onClick={() => { setCreating(true); setError('') }}>新建目录</Btn>)}
        {error && <div role="alert">{error}</div>}
        <GlassDialogFooter>
          <GlassDialogClose>取消</GlassDialogClose>
          <GlassDialogClose variant="solid" disabled={folder === '/'} onClick={() => setPath(folder)}>使用此目录</GlassDialogClose>
        </GlassDialogFooter>
      </GlassDialogContent>
    </GlassDialog>
  </div>
}

function DirectoryFieldVirtual({label, value, onOpen}: Any) {
  return <div role="group" aria-label={label} className="flex flex-col gap-1">
    <div className="text-xs font-medium opacity-80">{label}</div>
    <div className="flex items-center gap-2">
      <button className={fieldCls + ' !h-auto min-h-11 break-all text-left'} onClick={onOpen}>{value || '请选择目录'}</button>
      <Btn size="sm" onClick={onOpen}>选择…</Btn>
    </div>
  </div>
}

const BUILTIN_SOURCES = [
  { id: 'mikan_cn', label: '蜜柑计划（国内）', url: 'https://mikanime.tv', hint: '国内直连优先；可改为镜像或反向代理（请求 <地址>/RSS/Search?searchstr=关键词）' },
  { id: 'dmhy', label: '动漫花园 DMHY', url: 'https://www.dmhy.org', hint: '中文字幕组 RSS 搜索（请求 <地址>/topics/rss/rss.xml?keyword=关键词）' },
  { id: 'acg_rip', label: 'ACG.RIP', url: 'https://acg.rip', hint: '中文字幕组 RSS 搜索（请求 <地址>/.xml?term=关键词）' },
  { id: 'mikan', label: '蜜柑计划（国际）', url: 'https://mikanani.me', hint: '原主站，部分地区可能需要代理' },
  { id: 'nyaa_land', label: 'Nyaa.land（镜像）', url: 'https://nyaa.land', hint: 'Nyaa 镜像，部分网络可能触发 Cloudflare 校验' },
  { id: 'nyaa', label: 'Nyaa.si', url: 'https://nyaa.si', hint: 'BD/字幕组资源，部分地区可能需要代理' },
]

const TIMING_FIELDS = [
  ['network_seconds', '普通网络请求', 30, 1, 600],
  ['search_seconds', '搜索与元数据请求', 25, 1, 600],
  ['cloud_seconds', '网盘与媒体接口请求', 40, 1, 900],
  ['stream_seconds', '视频流连接等待', 600, 10, 86400],
  ['direct_seconds', '直连鉴权与探测', 10, 1, 120],
  ['notify_seconds', '通知与连接请求', 8, 1, 120],
  ['qr_poll_seconds', '115 扫码长轮询', 55, 35, 180],
  ['startup_seconds', '启动服务等待', 600, 10, 7200],
  ['transfer_seconds', '网盘取回总时限', 3600, 30, 86400],
  ['pending_retry_seconds', '收藏转移重试间隔', 300, 5, 86400],
  ['segment_delay_seconds', '下载后片头片尾扫描延迟', 12, 0, 600],
  ['placeholder_wait_seconds', '占位等待超时（秒）', 3, 0, 120],
  ['playback_direct_budget_seconds', '点播直连探测时限', 20, 1, 120],
  ['placeholder_request_seconds', '占位流请求时限', 20, 1, 120],
] as const

const TIMING_HELP: Record<string, string> = {
  network_seconds: '普通 HTTP 请求等待响应的上限。',
  search_seconds: '搜索资源和查询元数据时，每次请求的等待上限。',
  cloud_seconds: '调用网盘和媒体服务接口时，每次请求的等待上限。',
  stream_seconds: '视频代理连接和读取数据时允许的等待时间。',
  direct_seconds: '生成和探测网盘直连地址的等待上限。',
  notify_seconds: '发送通知或联动消息时等待接口响应的上限。',
  qr_poll_seconds: '等待 115 扫码状态的长请求上限，包含服务端等待时间。',
  startup_seconds: '等待内置媒体服务启动的最长时间。',
  transfer_seconds: '从网盘取回视频的总时限。',
  pending_retry_seconds: '收藏转移失败后，两次重试之间至少等待多久。',
  segment_delay_seconds: '下载完成并刷新媒体库后，等待多久再扫描片头片尾。',
  placeholder_wait_seconds: '过了这个时间还没取到真实视频就返回占位 HLS 流；0 表示不等待。',
  playback_direct_budget_seconds: '点播时校验 Jellyfin 权限、解析网盘直链并探测可用性的总时限；到期后回落 Jellyfin 流。',
  placeholder_request_seconds: '占位流请求处理与等待真实视频的总时限；到期后返回占位 HLS 流。',
}
const PLACEHOLDER_WAIT_FIELD = TIMING_FIELDS.find(([key]) => key === 'placeholder_wait_seconds')!

function TimingField({ f, set, field }: Any) {
  const [key, label, , min, max] = field
  return <Field label={label}>
    <input aria-label={label} type="number" min={min} max={max} value={f.timing[key]}
      onChange={(e: Any) => set('timing', { ...f.timing, [key]: e.target.value })}
      className="rounded-xl border border-current/20 bg-transparent px-3 py-2" />
    <span className="text-xs leading-5 opacity-70">{TIMING_HELP[key]}</span>
  </Field>
}

const TIMING_GROUPS = [
  { title: '后台检查与延迟', keys: ['pending_retry_seconds', 'segment_delay_seconds'] },
  { title: '点播启动', keys: ['playback_direct_budget_seconds', 'placeholder_request_seconds'] },
  { title: '请求等待上限', keys: ['network_seconds', 'search_seconds', 'cloud_seconds', 'stream_seconds', 'direct_seconds', 'notify_seconds', 'qr_poll_seconds'] },
  { title: '启动与传输时限', keys: ['startup_seconds', 'transfer_seconds'] },
]

function Settings(p: Any) {
  const { about, cfg, setCfg, theme, setTheme } = p
  const [adv, setAdv] = useState<boolean>(() => { try { return localStorage.getItem('anifin_advanced_settings') === '1' } catch { return false } })
  const toggleAdv = (v: boolean) => { setAdv(v); try { localStorage.setItem('anifin_advanced_settings', v ? '1' : '0') } catch {} }
  const [f, setF] = useState<Any>(() => ({
    timing: Object.fromEntries(TIMING_FIELDS.map(([key, , def]) => [key, cfg.timing?.[key] ?? def])),
    engine_enabled: cfg.engine?.enabled ?? true, engine_interval: cfg.engine?.interval_minutes ?? 120,
    follow_history_threshold: cfg.engine?.follow_history_threshold ?? 30,
    schedule_mode: cfg.engine?.schedule_mode || 'interval', daily_time: cfg.engine?.daily_time || '09:00',
    schedule_timezone: cfg.engine?.timezone || 'Asia/Shanghai',
    jf_refresh_enabled: cfg.jellyfin_refresh?.enabled ?? true,
    jf_refresh_time: cfg.jellyfin_refresh?.time || '02:00',
    public_base: cfg.public_base || '', user_meta_host: cfg.user_meta_host || '', stream_mode: cfg.stream_mode || 'direct',
    hls_ready_mode: cfg.placeholder_hls_ready_mode === 'endlist' ? 'endlist' : cfg.placeholder_hls_ready_mode === 'continue' ? 'continue' : 'fmp4',
    meta_enabled: (cfg.meta_sync || {}).enabled ?? true,
    meta_branch: (cfg.meta_sync || {}).branch || 'master',
    meta_interval: (cfg.meta_sync || {}).interval_minutes || 60,
    meta_mirror: (cfg.meta_sync || {}).mirror || 'github',
    meta_mirror_url: (cfg.meta_sync || {}).mirror_url || '',
    image_cache_ttl_days: cfg.image_cache_ttl_days ?? 90,
    f_minr: ((cfg.filter || {}).min_rating || 0) as any,
    f_kids: cfg.filter?.filter_kids ?? true,
    f_r18: cfg.filter?.filter_r18 ?? true,

    builtin_sources: Object.fromEntries(BUILTIN_SOURCES.map((x) => [x.id, {
      enabled: (cfg.sources?.[x.id]?.enabled ?? true),
      base_url: cfg.sources?.[x.id]?.base_url || x.url,
    }])),
    custom_sources: ((cfg.sources || {}).custom || []).map((x: Any) => ({ ...x })),
    asst_pick: !!(cfg.assistant || {}).pick_source,
    asst_verify: !!(cfg.assistant || {}).post_verify,
    asst_allow_github: (cfg.assistant || {}).allow_github !== false,
    asst_share_history: (cfg.assistant || {}).share_watch_history !== false,
    danmu_enabled: (cfg.danmu || {}).enabled ?? false,
    danmu_server_url: (cfg.danmu || {}).server_url || 'https://danmu-api.zccrs.heiyu.space',
    danmu_allowed_platforms: (cfg.danmu || {}).allowed_platforms || '',
  }))
  const set = (k: string, v: Any) => setF((o: Any) => ({ ...o, [k]: v }))
  const [srcName, setSrcName] = useState('')
  const [srcUrl, setSrcUrl] = useState('')
  const patchBuiltin = (id: string, key: string, val: Any) => setF((o: Any) => ({
    ...o, builtin_sources: { ...(o.builtin_sources || {}), [id]: { ...(o.builtin_sources?.[id] || {}), [key]: val } },
  }))
  const addRssSource = () => {
    const url = srcUrl.trim()
    if (!url) { showBanner('请填写 RSS/Atom 搜索地址（用 {query} 表示关键词）'); return }
    const entry = { id: 's' + Date.now().toString(36), name: srcName.trim() || '自定义来源', url, enabled: true }
    setF((o: Any) => ({ ...o, custom_sources: [...(o.custom_sources || []), entry] }))
    setSrcName(''); setSrcUrl('')
  }
  const delRssSource = (id: string) => setF((o: Any) => ({
    ...o, custom_sources: (o.custom_sources || []).filter((x: Any) => x.id !== id),
  }))
  const patchRssSource = (id: string, key: string, val: Any) => setF((o: Any) => ({
    ...o, custom_sources: (o.custom_sources || []).map((x: Any) => x.id === id ? { ...x, [key]: val } : x),
  }))
  const initRef = useRef<Any>(null)
  if (initRef.current === null) initRef.current = JSON.stringify(f)
  const [dirty, setDirty] = useState(false)
  useEffect(() => { setDirty(JSON.stringify(f) !== initRef.current) }, [f])
  useEffect(() => { p.setSettingsDirty && p.setSettingsDirty(dirty) }, [dirty])
  useEffect(() => () => { p.setSettingsDirty && p.setSettingsDirty(false) }, [])
  const [nType, setNType] = useState('webhook')
  const [nUrl, setNUrl] = useState('')
  const [nTok, setNTok] = useState('')
  const [nChat, setNChat] = useState('')
  const chans = (cfg.notify && cfg.notify.channels) || []
  const addChan = async () => {
    const r = await post('/api/notify/channels/add', { type: nType, url: nUrl, token: nTok, chat: nChat })
    if (r.ok) {
      setCfg((c: Any) => ({ ...c, notify: { ...(c.notify || {}), channels: r.channels } }))
      setNUrl(''); setNTok(''); setNChat('')
      showBanner('已添加通知渠道')
    } else showBanner('添加失败：' + (r.error || ''))
  }
  const delChan = async (id: string) => {
    const r = await post('/api/notify/channels/remove', { id })
    if (r.ok) { setCfg((c: Any) => ({ ...c, notify: { ...(c.notify || {}), channels: r.channels } })); showBanner('已删除通知渠道') }
  }
  const [metaSt, setMetaSt] = useState<Any>(null)
  const loadMetaSt = () => api('/api/meta/sync').then((d) => { if (d && d.ok) setMetaSt(d); return d })
  useEffect(() => { loadMetaSt() }, [])
  useEffect(() => {
    let live = true
    const t = setInterval(() => api('/api/meta/sync').then((d) => { if (live && d && d.ok) setMetaSt(d) }), 5000)
    return () => { live = false; clearInterval(t) }
  }, [])
  const [metaBranches, setMetaBranches] = useState<string[]>([])
  const [metaBranchBusy, setMetaBranchBusy] = useState(false)
  const [metaBranchErr, setMetaBranchErr] = useState('')
  const loadMetaBranches = async () => {
    setMetaBranchBusy(true); setMetaBranchErr('')
    try {
      const r = await post('/api/meta/sync/branches', {
        branch: f.meta_branch || 'master',
        mirror: f.meta_mirror || 'github',
        mirror_url: f.meta_mirror === 'custom' ? String(f.meta_mirror_url || '').trim() : '',
      })
      if (r && r.ok) {
        const list: string[] = Array.isArray(r.branches) ? r.branches : []
        setMetaBranches(list)
        if (list.length && !list.includes(String(f.meta_branch || ''))) set('meta_branch', list[0])
      } else setMetaBranchErr(String((r && r.error) || '获取分支失败'))
    } catch (e) { setMetaBranchErr('获取分支失败') }
    finally { setMetaBranchBusy(false) }
  }
  useEffect(() => {
    const t = setTimeout(() => { loadMetaBranches() }, 500)
    return () => clearTimeout(t)
  }, [f.meta_mirror, f.meta_mirror_url])
  const [connectInfo, setConnectInfo] = useState<Any>(null)
  const [connectDlg, setConnectDlg] = useState(false)
  const [asstStatus, setAsstStatus] = useState<Any>(null)
  const [asstPing, setAsstPing] = useState<Any>(null)
  const asstPingRef = useRef(0)
  const asstPingTimerRef = useRef<number | null>(null)
  const reloadConnectInfo = () => api('/api/assistant/connect').then((d) => { if (d && d.ok) setConnectInfo(d); return d })
  useEffect(() => { reloadConnectInfo() }, [])
  useEffect(() => {
    let live = true
    const load = () => api('/api/assistant/status').then((d) => { if (live && d && d.ok) setAsstStatus(d) })
    load()
    const t = setInterval(load, 4000)
    return () => { live = false; clearInterval(t) }
  }, [])
  const runAssistantPing = async (manual: boolean) => {
    try {
      const r: Any = await post('/api/assistant/ping', {})
      setAsstPing(r)
      clearTimeout(asstPingTimerRef.current ?? undefined)
      asstPingTimerRef.current = setTimeout(() => {
        asstPingTimerRef.current = null
        setAsstPing(null)
      }, 10000)
      if (manual) {
        if (r && r.sent) showBanner('已向小龙猫发送连接检查，等待回应…')
        else if (r && r.endpoint === false) showBanner('尚未配置小龙猫消息接口，无法发送连接检查')
        else showBanner('连接检查发送失败：' + ((r && r.error) || '未知错误'))
      }
      const st = await api('/api/assistant/status')
      if (st && st.ok) setAsstStatus(st)
    } catch {
      if (manual) showBanner('连接检查请求失败')
      else setAsstPing({ sent: false, endpoint: null, error: 'ping failed' })
    }
  }
  useEffect(() => () => clearTimeout(asstPingTimerRef.current ?? undefined), [])
  useEffect(() => {
    const el = document.getElementById('set-assistant')
    if (!el || typeof IntersectionObserver === 'undefined') return
    let live = true
    const obs = new IntersectionObserver((entries) => {
      if (!live || !entries.some((e) => e.isIntersecting)) return
      const now = Date.now()
      if (now - asstPingRef.current < 30000) return
      asstPingRef.current = now
      runAssistantPing(false)
    }, { threshold: 0.15 })
    obs.observe(el)
    return () => { live = false; obs.disconnect() }
  }, [])
  useEffect(() => { if (connectDlg) reloadConnectInfo() }, [connectDlg])
  const agoText = (sec: number) => sec == null ? '' : sec < 60 ? sec + ' 秒' : sec < 3600 ? Math.floor(sec / 60) + ' 分钟' : Math.floor(sec / 3600) + ' 小时'
  const asstTimeoutMin = Math.max(1, Math.round(((asstStatus && (asstStatus.probe_timeout || asstStatus.offline_timeout)) || 180) / 60))
  const asstCheckWaiting = !!(asstStatus && asstStatus.waiting && asstStatus.pending_probe && asstStatus.pending_probe.kind === 'check')
  const copyConnect = async () => {
    let t = connectInfo && connectInfo.text
    if (!t) {
      const d = await api('/api/assistant/connect')
      if (d && d.ok) { setConnectInfo(d); t = d.text }
    }
    if (!t) { showBanner('获取连接说明失败'); return }
    try { await navigator.clipboard.writeText(t) }
    catch (e) {
      const ta = document.createElement('textarea'); ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0'
      document.body.appendChild(ta); ta.select()
      try { document.execCommand('copy') } catch (e2) {}
      ta.remove()
    }
    showBanner('已复制连接说明，去小龙猫对话粘贴即可')
  }
  const save = async () => {
    const patch: Any = {
      timing: Object.fromEntries(TIMING_FIELDS.map(([key]) => [key, Number(f.timing[key])])),
      engine: { enabled: !!f.engine_enabled, interval_minutes: Number(f.engine_interval),
        follow_history_threshold: Math.max(1, Number(f.follow_history_threshold) || 30),
        schedule_mode: f.schedule_mode, daily_time: f.daily_time, timezone: f.schedule_timezone },
      jellyfin_refresh: { enabled: !!f.jf_refresh_enabled, time: f.jf_refresh_time || '02:00' },
      public_base: f.public_base,
      user_meta_host: String(f.user_meta_host || '').trim(), stream_mode: f.stream_mode,
      placeholder_hls_ready_mode: f.hls_ready_mode === 'endlist' ? 'endlist' : f.hls_ready_mode === 'continue' ? 'continue' : 'fmp4',
      image_cache_ttl_days: f.image_cache_ttl_days === 'never' ? 0 : Math.max(0, Number(f.image_cache_ttl_days) || 0),
      meta_sync: {
        mode: 'git', enabled: !!f.meta_enabled,
        branch: String(f.meta_branch || '').trim() || 'master',
        interval_minutes: Number(f.meta_interval) || 60,
        priority: 'official',
        mirror: f.meta_mirror || 'github',
        mirror_url: f.meta_mirror === 'custom' ? String(f.meta_mirror_url || '').trim() : '',
      },
      filter: { min_rating: Number(f.f_minr) || 0, filter_kids: !!f.f_kids, filter_r18: !!f.f_r18 },
      sources: {
        ...Object.fromEntries(BUILTIN_SOURCES.map((x) => {
          const v = (f.builtin_sources || {})[x.id] || {}
          return [x.id, { enabled: v.enabled !== false, base_url: String(v.base_url || x.url).trim() || x.url }]
        })),
        custom: (f.custom_sources || []).map((x: Any) => ({ id: String(x.id || ''), name: String(x.name || '自定义来源').trim(), url: String(x.url || '').trim(), enabled: x.enabled !== false })).filter((x: Any) => x.url),
      },
      danmu: {
        enabled: !!f.danmu_enabled,
        server_url: String(f.danmu_server_url || '').trim(),
        allowed_platforms: String(f.danmu_allowed_platforms || '').trim(),
      },
      assistant: { pick_source: !!f.asst_pick, post_verify: !!f.asst_verify, allow_github: !!f.asst_allow_github, share_watch_history: !!f.asst_share_history },
    }

    const r = await post('/api/config', patch)
    if (r.ok) {
      setCfg(r.config)
      if (typeof p.loadLibrary === 'function') p.loadLibrary()
      initRef.current = JSON.stringify(f)
      setDirty(false)
      p.setSettingsDirty && p.setSettingsDirty(false)
      if (typeof r.user_meta_host_updated === 'number') {
        showBanner(r.user_meta_host_updated >= 0 ? `设置已保存，已更新 ${r.user_meta_host_updated} 个用户元数据地址` : '设置已保存，但更新用户元数据地址失败，请查看日志')
      } else if (r.danmu && r.danmu.error) {
        showBanner('设置已保存，但 Jellyfin 弹幕插件同步失败：' + r.danmu.error)
      } else if (r.danmu && r.danmu.embedded && r.danmu.changed) {
        showBanner('弹幕设置已保存，Jellyfin 正在重启以加载插件')
      } else {
        showBanner('设置已保存')
      }
      loadMetaSt()
    } else showBanner('保存失败：' + (r.error || ''))
  }

  return (
    <div className="flex flex-col gap-4">
      <Panel id="set-advanced" className="p-4">
        <label className="flex items-center justify-between gap-2 text-sm">
          <span className="font-semibold">高级选项</span>
          <span className="flex items-center gap-2 text-xs text-[color:var(--text-3)]">
            <input aria-label="高级选项" type="checkbox" checked={adv} onChange={e => toggleAdv(e.target.checked)} /> 显示高级设置
          </span>
        </label>
        <div className="mt-1 text-xs leading-5 text-[color:var(--text-3)]">开启后显示用户元数据 Host、图片缓存保留时间、超时参数与下载来源等高级设置。</div>
        {adv && (
          <div className="mt-3 border-t border-current/10 pt-3">
            <Field label="用户元数据 Host（高级）">
              <input aria-label="用户元数据 Host" value={f.user_meta_host || ''}
                placeholder={cfg.user_meta_host_default || '留空自动（懒猫环境优先）'}
                onChange={e => set('user_meta_host', e.target.value)}
                className="rounded-xl border border-current/20 bg-transparent px-3 py-2" />
              <span className="text-xs leading-5 opacity-70">写入用户元数据里已下载视频 .strm 的地址前缀。留空默认以懒猫环境为主（当前默认：{cfg.user_meta_host_default || '—'}）；保存后会自动更新用户元数据里的 .strm。播放反代地址仍按访问方 Host 动态计算，支持多域名，不写死。</span>
            </Field>
            <Field label="本地图片缓存保留时间">
              <select aria-label="本地图片缓存保留时间" value={f.image_cache_ttl_days === 0 ? 'never' : String(f.image_cache_ttl_days)}
                onChange={e => set('image_cache_ttl_days', e.target.value === 'never' ? 'never' : Number(e.target.value))}
                className="rounded-xl border border-current/20 bg-transparent px-3 py-2">
                {[1, 30, 60, 90, 180, 365].map(n => <option key={n} value={n}>{n} 天</option>)}
                <option value="never">永不清理</option>
              </select>
              <span className="text-xs leading-5 opacity-70">缓存图片连续指定天数未访问后自动删除；默认 90 天。</span>
            </Field>
          </div>
        )}
      </Panel>

      <Panel id="set-basic" className="p-4">
        <div className="mb-3 text-[17px] font-semibold tracking-[-0.01em]">基础设置</div>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <Row f={f} set={set} label="对外访问地址" k="public_base" ph="https://..." />
        </div>
        <div className="mt-4 text-xs font-semibold text-[color:var(--text-3)]">过滤规则（仅影响首页/库的展示与搜索，不删除元数据或视频）</div>
        <div className="mt-2 grid grid-cols-1 gap-3 md:grid-cols-2">
          <Row f={f} set={set} label="最低评分（0 = 不过滤）" k="f_minr" ph="0" />
          <div className="flex items-center justify-between gap-2 whitespace-nowrap">
            <Toggle label="过滤儿童剧" labelSide="left" checked={!!f.f_kids} onChange={(v: boolean) => set('f_kids', v)} />
            <Toggle label="过滤 R18" labelSide="left" checked={!!f.f_r18} onChange={(v: boolean) => set('f_r18', v)} />
          </div>
        </div>
        <div className="mt-2 text-[11px] leading-4 text-[color:var(--text-3)]">元数据统一在三层视图中：上层是用户可写层（用户/小龙猫手动修改所在层）；中层是临时数据写入层——按需下载的图片缓存（FUSE 命中才落盘，按设置的保留天数自动清理）；底层是只读的官方 git 同步与镜像基座。用户库与元数据分离。本地视频目录在「存储与下载」中选择。</div>
      </Panel>

      <Panel id="set-timing" className="p-4">
        <div className="mb-3 text-[17px] font-semibold">超时与计划任务</div>
        <Toggle label="启用 Jellyfin 每日媒体库刷新" checked={!!f.jf_refresh_enabled} onChange={(v: boolean) => set('jf_refresh_enabled', v)} />
        <div className="mt-3 max-w-sm">
          <Field label="Jellyfin 刷新时间"><input aria-label="Jellyfin 刷新时间" type="time" value={f.jf_refresh_time} onChange={e => set('jf_refresh_time', e.target.value)} className="rounded-xl border border-current/20 bg-transparent px-3 py-2" /></Field>
          <p className="mt-1 text-xs opacity-75">按追番设置中的时区执行；默认每天 02:00。</p>
        </div>
        <Toggle label="启用自动追番" checked={!!f.engine_enabled} onChange={(v: boolean) => set('engine_enabled', v)} />
        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
          <Field label="追番调度模式">
            <select aria-label="追番调度模式" className="rounded-xl border border-current/20 bg-transparent px-3 py-2" value={f.schedule_mode}
              onChange={e => set('schedule_mode', e.target.value)}>
              <option value="interval">按检查间隔</option><option value="daily">每天指定时间</option>
            </select>
          </Field>
          {f.schedule_mode === 'daily' ? <>
            <Field label="每日执行时间"><input aria-label="每日执行时间" type="time" value={f.daily_time} onChange={e => set('daily_time', e.target.value)} className="rounded-xl border border-current/20 bg-transparent px-3 py-2" /></Field>
            <Field label="时区"><input aria-label="时区" value={f.schedule_timezone} onChange={e => set('schedule_timezone', e.target.value)} className="rounded-xl border border-current/20 bg-transparent px-3 py-2" /></Field>
          </> : <Field label="默认追番检查间隔（分钟）"><input aria-label="默认追番检查间隔（分钟）" type="number" min={1} max={43200} value={f.engine_interval}
            onChange={e => set('engine_interval', e.target.value)} className="rounded-xl border border-current/20 bg-transparent px-3 py-2" /></Field>}
        </div>
        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
          <Field label="追番自动下载历史阈值（集）">
            <input aria-label="追番自动下载历史阈值（集）" type="number" min={1} max={9999} value={f.follow_history_threshold}
              onChange={e => set('follow_history_threshold', e.target.value)} className="rounded-xl border border-current/20 bg-transparent px-3 py-2" />
            <span className="text-xs leading-5 opacity-70">总集数小于 {Math.max(1, Number(f.follow_history_threshold) || 30)} 集时追番自动下载已有历史；达到或超过时只追新集（详情页可手动「补全所有视频」）。默认 30。</span>
          </Field>
        </div>
        <p className="mt-2 text-xs opacity-75">每日模式按所选时区执行，停机错过后会在当天恢复时补查。下载进度由事件与必要兜底任务触发检查。</p>
        {adv && TIMING_GROUPS.map(group => <div key={group.title}>
        <div className="mt-4 text-sm font-semibold">{group.title}（秒）</div>
        <div className="mt-2 grid grid-cols-1 gap-3 md:grid-cols-2">
          {TIMING_FIELDS.filter(([key]) => group.keys.includes(key)).map(field => <TimingField key={field[0]} f={f} set={set} field={field} />)}
        </div>
        </div>)}
      </Panel>

      <Panel id="set-jellyfin" className="p-4">
        <div className="font-semibold">内置媒体服务</div>
        <div className="mt-3 flex flex-col gap-1 text-sm">
          <label htmlFor="stream-mode">视频传输模式</label>
          <select id="stream-mode" className="rounded-xl border border-current/20 bg-transparent px-3 py-2"
            value={f.stream_mode} onChange={(e) => set('stream_mode', e.target.value)}>
            <option value="proxy">代理中转</option>
            <option value="direct">优先直连</option>
          </select>
          <span className="text-xs opacity-75">直连会向播放器提供网盘临时链接。网盘要求凭据或无法验证时自动使用代理，转码仍由媒体服务处理。</span>
        </div>
        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
          <TimingField f={f} set={set} field={PLACEHOLDER_WAIT_FIELD} />
        </div>
        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
          <Field label="HLS 真实就绪处理" htmlFor="hls-ready-mode">
            <select id="hls-ready-mode" aria-label="HLS 真实就绪处理" className="rounded-xl border border-current/20 bg-transparent px-3 py-2"
              value={f.hls_ready_mode} onChange={(e) => set('hls_ready_mode', e.target.value)}>
              <option value="fmp4">渐进 fMP4 续播（默认）</option>
              <option value="endlist">提示后等待重新点播</option>
              {f.hls_ready_mode === 'continue' ? <option value="continue">旧版 2 秒 TS 续播（兼容）</option> : null}
            </select>
            <span className="text-xs leading-5 opacity-75">默认渐进 fMP4 续播：6 秒占位素材分为两个带关键帧的 3 秒 fMP4 片段，状态字幕作为可选字幕轨封装在视频片段里，每 3 秒随下一片更新；PlaybackInfo 仍为兼容 SenPlayer 提供外部状态字幕流。真实视频就绪后保留原视频编码，ffmpeg 流式输出关键帧对齐的 fragmented MP4 分片（通常 2–4 秒，长 GOP 最多 12 秒）并追加到播放清单，第一片就绪即可续播，不必等待整集封装；音频统一封装为 AAC，init.mp4 与分片支持 Range。等待重新点播：维持占位画面和状态提示，用户再次点击后走原视频路径。</span>
          </Field>
        </div>
        <div className="mt-3 flex flex-wrap gap-2">
          <Btn size="sm" onClick={() => copyText(window.location.origin + '/jellyfin', '服务地址')}>复制服务地址</Btn>
          <Btn size="sm" onClick={() => api('/api/jellyfin/test').then((r) => showBanner(r.ok ? '连接正常 ' + (r.server || '') + ' ' + (r.version || '') : '连接失败：' + (r.error || '')))}>测试连接</Btn>
        </div>
        <div className="mt-4">
          <div className="mb-2 text-xs font-semibold text-[color:var(--text-3)]">媒体用户（{p.jfUsers.length}）</div>
          {p.jfUsers.map((u: Any) => (
            <div key={u.id} className="flex items-center gap-1.5 border-b border-current/10 py-1.5 text-sm">
              <button className="min-w-0 flex-1 truncate text-left" title="点击复制用户名" onClick={() => copyText(u.name, '用户名')}>
                {u.name}{u.admin ? '（管理员）' : ''}
              </button>
              <Btn size="sm" className="!h-10 !px-3 !text-xs" onClick={() => copyText(u.name, '用户名')}>复制用户名</Btn>
              <Btn size="sm" className="!h-10 !px-3 !text-xs" onClick={() => u.password ? copyText(u.password, '密码') : showBanner('该用户没有保存密码（可在媒体服务里重置）')}>复制密码</Btn>
              <Btn size="sm" className="!h-10 !px-3 !text-xs" onClick={() => p.delJfUser(u)}>删除</Btn>
            </div>
          ))}
          <div className="mt-2 grid grid-cols-1 gap-2 md:grid-cols-2">
            <Inp placeholder="新用户名" value={p.jfNewName} onValueChange={p.setJfNewName} clearable={false} />
            <Inp placeholder="密码（可空）" value={p.jfNewPass} onValueChange={p.setJfNewPass} clearable={false} />
          </div>
          <div className="mt-2 flex items-center gap-2">
            <Btn size="sm" onClick={p.addJfUser}>新建用户</Btn>
            {p.jfMsg && <span className="text-xs text-[color:var(--text-3)]">{p.jfMsg}</span>}
          </div>
        </div>
        <div className="mt-4 border-t border-current/10 pt-3">
          <div className="mb-1 text-sm font-semibold">弹幕</div>
          <div className="mb-3 text-xs leading-5 text-[color:var(--text-3)]">通过 Jellyfin Danmu 插件连接 danmu_api，SenPlayer 等客户端可在播放时读取 XML 弹幕。首次启用会安装插件并重启内置 Jellyfin。</div>
          <Toggle label="启用 danmu_api 弹幕" checked={!!f.danmu_enabled} onChange={(v: boolean) => set('danmu_enabled', v)} />
          <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
            <Field label="danmu_api 地址">
              <input aria-label="danmu_api 地址" value={f.danmu_server_url}
                placeholder="https://danmu-api.zccrs.heiyu.space"
                onChange={e => set('danmu_server_url', e.target.value)}
                className="rounded-xl border border-current/20 bg-transparent px-3 py-2" />
              <span className="text-xs leading-5 opacity-70">填写 danmu_api 的基础地址；如果服务启用了 TOKEN，把 token 路径一并填入。</span>
            </Field>
            <Field label="允许的平台（可选）">
              <input aria-label="允许的平台（可选）" value={f.danmu_allowed_platforms}
                placeholder="留空不限制，例如 bilibili1,qq"
                onChange={e => set('danmu_allowed_platforms', e.target.value)}
                className="rounded-xl border border-current/20 bg-transparent px-3 py-2" />
              <span className="text-xs leading-5 opacity-70">多个平台 ID 用英文逗号分隔，具体 ID 取决于 danmu_api 配置。</span>
            </Field>
          </div>
        </div>
      </Panel>

      <Panel id="set-mounts" className="p-4">
        <div className="mb-3 text-[17px] font-semibold tracking-[-0.01em]">存储与下载（挂载）</div>
        <VideoTarget cfg={cfg} setCfg={setCfg} />
        <VideoTarget cfg={cfg} setCfg={setCfg} fallback />
        {!p.mounts.some((m: Any) => !m.fixed && m.type === '115') && cfg.storage?.['115']?.has_cookies && (
          <div className="mb-2 rounded-xl border border-current/10 bg-current/[0.03] px-3 py-2 text-xs text-[color:var(--text-3)]">
            115 已登录
            {cfg.storage['115'].client?.label ? (' · 实际登录端：' + cfg.storage['115'].client.label + (cfg.storage['115'].client.ssoent ? '（' + cfg.storage['115'].client.ssoent + '）' : '') + (cfg.storage['115'].client.matched === false ? '（与所选端不一致）' : '')) : ' · 实际登录端未知'}
          </div>
        )}
        {cfg.storage?.['quark'] && (cfg.storage.quark.has_cookies || cfg.storage.quark.has_token || cfg.storage.quark.login_mode) && (
          <div className="mb-2 rounded-xl border border-current/10 bg-current/[0.03] px-3 py-2 text-xs text-[color:var(--text-3)]">
            夸克已登录
            {cfg.storage.quark.client?.label ? (' · 实际登录端：' + cfg.storage.quark.client.label + (cfg.storage.quark.client.matched === false ? '（与所选端不一致）' : '')) : ' · 实际登录端未知'}
          </div>
        )}
        {!cfg.storage?.['quark']?.has_cookies && (cfg.storage?.['quark']?.has_token || cfg.storage?.['quark']?.login_mode === 'tv') && (
          <div role="alert" className="mb-2 rounded-xl border border-amber-400/40 bg-amber-400/10 px-3 py-2 text-xs leading-5 text-amber-600 dark:text-amber-300">
            当前夸克是 TV 端登录，只拿到 access_token/refresh_token，没有网页 Cookie；夸克离线下载接口只认网页扫码 Cookie，所以无法提交离线下载。请在下方「挂载向导」选择夸克网盘并重新网页扫码登录，扫码成功后现有夸克挂载会自动切换为网页登录。
          </div>
        )}
        {cfg.video_target && !cfg.video_target.mount_id && <Acceleration mounts={p.mounts} />}
        {p.mounts.filter((m: Any) => !m.fixed).map((m: Any) => (
          <div key={m.id} className="flex items-center gap-2 border-b border-current/10 py-1.5 text-sm">
            <span className="font-medium">{m.name}</span>
            <span className="text-xs text-[color:var(--text-3)]">{m.type}</span>
            {m.type === '115' && m.client?.label ? (
              <span className="text-xs text-[color:var(--text-3)]">· 实际登录端：{m.client.label}{m.client.ssoent ? '（' + m.client.ssoent + '）' : ''}{m.client.matched === false ? '（与所选端不一致）' : ''}</span>
            ) : m.type === '115' && m.client === undefined && cfg.storage?.['115']?.has_cookies ? (
              <span className="text-xs text-[color:var(--text-3)]">· 实际登录端未知</span>
            ) : m.type === 'quark' && m.client?.label ? (
              <span className="text-xs text-[color:var(--text-3)]">· 实际登录端：{m.client.label}{m.client.matched === false ? '（与所选端不一致）' : ''}</span>
            ) : m.type === 'quark' && m.client === undefined && (cfg.storage?.['quark']?.has_cookies || cfg.storage?.['quark']?.has_token || cfg.storage?.['quark']?.login_mode) ? (
              <span className="text-xs text-[color:var(--text-3)]">· 实际登录端未知</span>
            ) : null}
            <div className="ml-auto flex gap-1">
              <Btn size="sm" className="!h-10 !px-3 !text-xs" onClick={() => p.testMount(m)}>测试</Btn>
              <Btn size="sm" className="!h-10 !px-3 !text-xs" onClick={() => p.delMount(m)}>删除</Btn>
            </div>
          </div>
        ))}
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <Btn size="sm" material="tinted" className="bg-[var(--accent)] text-white" onClick={() => p.setWiz && p.setWiz({ open: true, step: 1, type: '115', name: '', cred: {}, loginApp: 'web', quarkLoginMode: 'web', mountId: '', root: '', msg: '' })}>挂载向导</Btn>
          <span className="text-xs text-[color:var(--text-3)]">通过向导添加 115 / 夸克 挂载</span>
        </div>
        <MountWizard p={p} />
      </Panel>

      <Panel id="set-notify" className="p-4">
        <div className="mb-3 text-[17px] font-semibold tracking-[-0.01em]">通知渠道</div>
        <div className="text-xs text-[color:var(--text-3)]">可添加多个通知渠道，添加后立即生效，无需保存。</div>
        <div className="mt-3">
          {chans.length === 0 && <div className="py-2 text-xs text-[color:var(--text-3)]">还没有通知渠道</div>}
          {chans.map((ch: Any) => (
            <div key={ch.id} className="flex items-center gap-2 border-b border-current/10 py-2 text-sm">
              <span className="w-20 shrink-0 font-medium">{ch.type === 'webhook' ? 'Webhook' : ch.type === 'bark' ? 'Bark' : 'Telegram'}</span>
              <span className="min-w-0 flex-1 truncate text-xs text-[color:var(--text-3)]">{ch.type === 'telegram' ? (ch.chat || '') : (ch.url || '')}</span>
              <Btn size="sm" className="!h-10 !px-3 !text-xs" onClick={() => delChan(ch.id)}>删除</Btn>
            </div>
          ))}
        </div>
        <div className={'mt-3 grid grid-cols-1 gap-2 ' + (nType === 'telegram' ? 'md:grid-cols-[140px_1fr_1fr_auto]' : 'md:grid-cols-[140px_1fr_auto]')}>
          <Sel label="类型" value={nType} onValueChange={setNType} options={[{value:'webhook',label:'Webhook'},{value:'bark',label:'Bark'},{value:'telegram',label:'Telegram'}]} className="!w-full" />
          {nType === 'telegram' ? (
            <>
              <Field label="Bot Token">
                <Inp placeholder="Bot Token" value={nTok} onValueChange={setNTok} clearable={false} />
              </Field>
              <Field label="Chat ID">
                <Inp placeholder="Chat ID" value={nChat} onValueChange={setNChat} clearable={false} />
              </Field>
            </>
          ) : (
            <Field label={nType === 'bark' ? 'Bark 地址' : 'Webhook 地址'}>
              <Inp placeholder={nType === 'bark' ? 'https://api.day.app/...' : 'https://...'} value={nUrl} onValueChange={setNUrl} clearable={false} />
            </Field>
          )}
          <div className="flex items-end gap-2">
            <Btn size="sm" material="tinted" className="bg-[var(--accent)] text-white" onClick={addChan}>添加渠道</Btn>
            <Btn size="sm" onClick={() => post('/api/notifications/test', {}).then((r) => showBanner(r.ok ? '已发送测试通知' : '发送失败'))}>发送测试</Btn>
          </div>
        </div>
      </Panel>

      <Panel id="set-bili" className="p-4">
        <div className="mb-1 text-[17px] font-semibold tracking-[-0.01em]">视频下载来源：哔哩哔哩</div>
        <div className="mb-3 text-xs leading-5 text-[color:var(--text-3)]">扫码登录后可查看哔哩哔哩账号与大会员状态；追番会结合已启用的下载来源查找资源。其他下载来源和镜像站点可在下方配置。</div>
        <div className="mb-2 text-xs text-[color:var(--text-3)]">
          {p.biliSt ? (p.biliSt.ok ? '已登录：' + (p.biliSt.uname || '') + (p.biliSt.vip ? '（大会员）' : '') : '未登录') : '正在检查登录状态…'}
        </div>
        <div className="flex items-center gap-3">
          {p.biliSt && p.biliSt.ok ? (
            <Btn size="sm" onClick={() => post('/api/bili/logout', {}).then((r: Any) => { showBanner(r.ok ? '已退出哔哩哔哩登录' : '退出失败：' + (r.error || '')); if (p.loadBili) p.loadBili() })}>退出登录</Btn>
          ) : (
            <Btn size="sm" onClick={() => p.startQR('bili')}>B 站扫码登录</Btn>
          )}
          <Btn size="sm" onClick={() => (p.loadBili ? p.loadBili() : Promise.resolve()).then(() => showBanner('已刷新 B 站登录状态'))}>检查登录状态</Btn>
        </div>
      </Panel>

      {adv && (
      <Panel id="set-sources" className="p-4">
        <div className="mb-1 text-[17px] font-semibold tracking-[-0.01em]">其他视频下载来源与镜像站点</div>
        <div className="mb-3 text-xs leading-5 text-[color:var(--text-3)]">已内置常用 RSS/BT 来源，优先排列国内可直连站点；在部分地区可能需要代理。可把地址改成自己的镜像域名或反向代理；任意提供 RSS/Atom 搜索接口的站点也可添加为自定义来源。</div>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {BUILTIN_SOURCES.map((src) => {
            const v = (f.builtin_sources || {})[src.id] || {}
            return (
              <div key={src.id} className="flex flex-col gap-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-sm font-medium">{src.label}</span>
                  <Toggle label="启用" labelSide="left" checked={v.enabled !== false} onChange={(on: boolean) => patchBuiltin(src.id, 'enabled', on)} />
                </div>
                <Inp value={v.base_url || ''} onValueChange={(x: string) => patchBuiltin(src.id, 'base_url', x)} placeholder={src.url} clearable={false} />
                <div className="text-[11px] leading-4 text-[color:var(--text-3)]">{src.hint}</div>
              </div>
            )
          })}
        </div>
        <div className="mt-4 border-t border-current/10 pt-3">
          <div className="mb-2 text-sm font-semibold">自定义 RSS 来源</div>
          <div className="mb-2 text-xs leading-5 text-[color:var(--text-3)]">地址中用 <code>{'{query}'}</code> 表示关键词；例如动漫花园 <code>https://www.dmhy.org/topics/rss/rss.xml?keyword={'{query}'}</code>、ACG.RIP <code>https://acg.rip/.xml?term={'{query}'}</code>。任何提供 RSS/Atom 搜索的站点或自建镜像都可添加。</div>
          {(f.custom_sources || []).length === 0 && <div className="py-2 text-xs text-[color:var(--text-3)]">还没有自定义来源</div>}
          {(f.custom_sources || []).map((x: Any) => (
            <div key={x.id} className="mb-2 grid grid-cols-1 gap-2 rounded-xl border border-current/10 p-2 md:grid-cols-[140px_1fr_auto_auto]">
              <Inp value={x.name || ''} onValueChange={(v: string) => patchRssSource(x.id, 'name', v)} placeholder="来源名称" clearable={false} />
              <Inp value={x.url || ''} onValueChange={(v: string) => patchRssSource(x.id, 'url', v)} placeholder="https://example.com/rss?q={query}" clearable={false} />
              <Toggle label="启用" labelSide="left" checked={x.enabled !== false} onChange={(v: boolean) => patchRssSource(x.id, 'enabled', v)} />
              <Btn size="sm" className="!h-10 !px-3 !text-xs" onClick={() => delRssSource(x.id)}>删除</Btn>
            </div>
          ))}
          <div className="mt-2 grid grid-cols-1 gap-2 md:grid-cols-[140px_1fr_auto]">
            <Inp value={srcName} onValueChange={setSrcName} placeholder="来源名称" clearable={false} />
            <Inp value={srcUrl} onValueChange={setSrcUrl} placeholder="https://.../rss?q={query}" clearable={false} />
            <Btn size="sm" onClick={addRssSource}>添加来源</Btn>
          </div>
          <div className="mt-2 text-[11px] leading-4 text-[color:var(--text-3)]">常见可配置站点：蜜柑计划（mikanani.me / mikanime.tv）、Nyaa（nyaa.si / nyaa.land）、动漫花园 DMHY、ACG.RIP、萌番组 Bangumi.moe、Anime Tosho、Tokyo Toshokan、Shana Project、末日动漫等；实际能否直连取决于你的网络。</div>
        </div>
      </Panel>
      )}

      <Panel id="set-meta" className="p-4">
        <div className="mb-3 text-[17px] font-semibold tracking-[-0.01em]">元数据同步</div>
        <div className="mb-4 rounded-xl border border-current/10 p-3">
          <div className="text-xs leading-5 opacity-75">元数据只读 git 层固定来自官方 git 同步与镜像基座；用户修改保存在用户可写层；图片缓存为临时数据写入层，按保留天数自动清理。</div>
          <div className="mt-3">
            <Toggle label="启用官方 git 定时同步" labelSide="left" checked={!!f.meta_enabled} onChange={(v: boolean) => set('meta_enabled', v)} />
          </div>
          <div className="mt-3">
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                <Field label="官方元数据仓库">
                  <div className="rounded-xl border border-current/10 px-3 py-2 text-sm">{about?.project?.meta_repo || 'anifin-meta'}（含年度元数据与媒体仓库）</div>
                  <span className="mt-1 block text-[11px] text-[color:var(--text-3)]">同步固定使用官方仓库及其年度仓库。</span>
                </Field>
                <Field label="分支">
                  <select aria-label="元数据分支" className="rounded-xl border border-current/20 bg-transparent px-3 py-2"
                    value={f.meta_branch || 'master'} onChange={e => set('meta_branch', e.target.value)}>
                    {(metaBranches.length ? metaBranches : [f.meta_branch || 'master']).map((b: string) => (
                      <option key={b} value={b}>{b}</option>
                    ))}
                  </select>
                  {metaBranchBusy ? <span className="mt-1 block text-[11px] text-[color:var(--text-3)]">正在获取分支…</span>
                    : metaBranchErr ? <span className="mt-1 block text-[11px] text-amber-500">{metaBranchErr}</span> : null}
                </Field>
                <Field label="定时刷新间隔（分钟）">
                  <input aria-label="元数据刷新间隔（分钟）" type="number" min={1} max={10080} className="rounded-xl border border-current/20 bg-transparent px-3 py-2"
                    value={f.meta_interval} onChange={e => set('meta_interval', e.target.value)} />
                </Field>
                <Field label="GitHub 加速通道（可选）">
                  <select aria-label="GitHub 加速通道" className="rounded-xl border border-current/20 bg-transparent px-3 py-2"
                    value={f.meta_mirror || 'github'} onChange={e => set('meta_mirror', e.target.value)}>
                    {(Array.isArray(metaSt?.mirrors) && metaSt.mirrors.length ? metaSt.mirrors : [
                      { id: 'github', label: 'GitHub 官方' },
                      { id: 'ghproxy', label: 'gh-proxy.com 加速' },
                      { id: 'ghfast', label: 'ghfast.top 加速' },
                      { id: 'kkgithub', label: 'kkgithub 镜像' },
                      { id: 'ghproxynet', label: 'ghproxy.net 加速' },
                      { id: 'custom', label: '自定义镜像地址' },
                    ]).map((x: Any) => <option key={x.id} value={x.id}>{x.label}</option>)}
                  </select>
                </Field>
                {f.meta_mirror === 'custom' && (
                  <Field label="自定义镜像前缀">
                    <Inp value={f.meta_mirror_url} onValueChange={(v: string) => set('meta_mirror_url', v)} placeholder="https://ghproxy.example.com/" clearable={false} />
                  </Field>
                )}
            </div>
            <p className="mt-2 text-xs leading-5 opacity-75">git 同步固定使用官方仓库 {about?.project?.meta_repo || '元数据仓库'} 及其年度元数据、媒体仓库；只拉取新版本变更写入只读 git 层，不会覆盖用户可写层修改。</p>
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-[color:var(--text-3)]">
            <span>当前版本：{metaSt?.version || metaSt?.active_commit || '内置基座'}</span>
            {metaSt?.source ? <span>· 来源：{metaSt.source}</span> : null}
            <span>· 手动触发同步会立即从官方 git 仓库增量拉取</span>
            {metaSt?.last_check ? <span>· 最近检查：{new Date(metaSt.last_check * 1000).toLocaleString()}</span> : null}
            {metaSt?.is_running ? <span>· 正在检查更新…</span> : null}
            {metaSt?.last_error ? <span className="text-red-500">· 上次失败：{metaSt.last_error}</span> : null}
            {metaSt && metaSt.has_git_base === false ? <span className="text-amber-500">· 当前镜像不含 git 基座</span> : null}
            <Btn size="sm" material="tinted" disabled={!!metaSt?.is_running} className="!h-9 !px-3 !text-xs bg-[var(--accent)] text-white" onClick={async () => {
              const r = await post('/api/meta/sync/check', {})
              showBanner(r.busy ? '正在检查更新…' : (r.ok ? '已手动触发元数据同步' : '同步失败：' + (r.error || '')))
              setTimeout(loadMetaSt, 800)
            }}>{metaSt?.is_running ? '正在同步…' : '手动触发同步'}</Btn>
          </div>
        </div>
      </Panel>

      <CommunitySettings />

      <Panel id="set-assistant" className="p-4">
        <div className="mb-2 text-[17px] font-semibold tracking-[-0.01em]">小龙猫联动</div>
        {asstStatus && asstStatus.status === 'key_invalid' && (
          <div role="alert" className="mb-3 rounded-xl border border-red-400/40 bg-red-500/10 px-3 py-2 text-xs leading-5 text-red-500">
            小龙猫已报告连接 key 失效，连接已断开。请重新复制连接说明发给小龙猫；收到新的有效 MCP 调用或在线状态上报后会自动恢复。
          </div>
        )}
        {asstStatus && asstStatus.status === 'offline' && (
          <div role="alert" className="mb-3 rounded-xl border border-amber-400/40 bg-amber-500/10 px-3 py-2 text-xs leading-5 text-amber-600">
            {asstStatus.offline_reason === 'message_no_response'
              ? `向小龙猫发送消息后等待 ${asstTimeoutMin} 分钟无回应，已视为断开。小龙猫下次调用 MCP 或上报在线后会自动恢复。`
                : asstStatus.offline_reason === 'check_no_response'
                ? `连接检查发出后等待 ${asstTimeoutMin} 分钟无回应，已视为断开。小龙猫下次调用 MCP 或上报在线后会自动恢复。`
                : '小龙猫当前离线。小龙猫下次调用 MCP 或上报在线后会自动恢复。'}
          </div>
        )}
        {asstStatus && asstStatus.status === 'disconnected' && (
          <div role="alert" className="mb-3 rounded-xl border border-current/20 bg-current/5 px-3 py-2 text-xs leading-5 text-[color:var(--text-2)]">
            已与小龙猫断开连接；需要重新发送新的连接说明才能再次连接。
          </div>
        )}
        {asstStatus && asstStatus.waiting && asstStatus.pending_probe && (
          <div role="status" className="mb-3 rounded-xl border border-current/20 bg-current/5 px-3 py-2 text-xs leading-5 text-[color:var(--text-3)]">
            {asstStatus.pending_probe.kind === 'check' ? '连接检查已发送' : '消息已发送'}，等待回应…（约 {Math.max(1, Math.ceil((asstStatus.pending_probe.remaining || 0) / 60))} 分钟内无回应将视为断开）
          </div>
        )}
        {asstPing && asstPing.endpoint === false && (
          <div role="status" className="mb-3 rounded-xl border border-current/20 bg-current/5 px-3 py-2 text-xs leading-5 text-[color:var(--text-3)]">
            尚未收到小龙猫上报的回调地址，暂时无法主动发探测消息；连接后会自动配置。
          </div>
        )}
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <Btn size="sm" material="tinted" disabled={asstCheckWaiting} onClick={() => runAssistantPing(true)}>{asstCheckWaiting ? '等待回应…' : '检查连接'}</Btn>
          <span className="text-xs text-[color:var(--text-3)]">主动向小龙猫消息接口发送连接检查；{asstTimeoutMin} 分钟无回应将视为断开。平时无通信不会自动离线。</span>
        </div>
        <div className="mb-4 flex flex-col gap-1 rounded-xl border border-current/10 bg-current/[0.02] px-3 py-2">
          <Toggle label="允许小龙猫读取我的观看历史（已看剧集、观看时长）与偏好" labelSide="left" checked={!!f.asst_share_history} onChange={(v: boolean) => set('asst_share_history', v as Any)} />
          <div className="text-xs leading-5 text-[color:var(--text-3)]">默认开启。开启后，小龙猫可通过 MCP 读取观看历史；连接在线且已协商消息回调时，经 Anifin /jellyfin 代理播放也会发送开始、停止及合并后的进度事件。直接连接 Jellyfin 的播放不经过 Anifin，无法触发事件。关闭后停止推送并拒绝读取。</div>
        </div>
        {!(asstStatus && asstStatus.connected) ? (
          <>
            <div className="text-xs leading-5 text-[color:var(--text-3)]">Anifin 不内置 AI。点下面的按钮，复制一段连接说明粘贴到小龙猫对话，小龙猫即可通过 MCP + 技能连接并管理你的番剧库（搜索、追番、改设置、排查问题等）。</div>
            <div className="mt-3">
              <GlassSlideToConfirm
                size="lg"
                shimmer
                hint
                resetAfter={1600}
                pendingLabel="正在打开…"
                successLabel="已打开"
                fillClassName="bg-[var(--accent)] text-white"
                className="w-full max-w-[360px]"
                onConfirm={() => { setConnectDlg(true) }}
              >
                向右滑动连接小龙猫
              </GlassSlideToConfirm>
            </div>
          </>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span className="inline-block size-2.5 rounded-full bg-emerald-500" />
              <span className="font-semibold">已连接小龙猫</span>
              <span className="text-xs text-[color:var(--text-3)]">
                在线{asstStatus.client ? ' · ' + asstStatus.client : ''}{asstStatus.ago != null ? ' · 最近活动 ' + agoText(asstStatus.ago) + '前' : ''}{asstStatus.waiting ? ' · 等待回应…' : ''}
              </span>
              <button className="ml-auto text-xs font-medium text-[var(--accent)]" onClick={() => setConnectDlg(true)}>连接说明</button>
              <button className="text-xs font-medium text-red-500" onClick={() => {
                const go = async () => {
                  const r = await post('/api/assistant/disconnect', {})
                  if (r && r.ok) {
                    showBanner('已断开小龙猫连接；重新连接需把新的连接说明发给小龙猫')
                    await reloadConnectInfo()
                    const st = await api('/api/assistant/status')
                    if (st && st.ok) setAsstStatus(st)
                  } else showBanner('断开失败：' + ((r && r.error) || ''))
                }
                if (p.setConfirmDlg) p.setConfirmDlg({ title: '断开小龙猫连接？', desc: '会立即失效当前连接 key；需要把新的连接说明重新发给小龙猫才能再次连接。', okLabel: '断开', run: go })
                else go()
              }}>断开连接</button>
            </div>
            <div className="mt-4 flex flex-col gap-3">
              <Toggle label="追番时由小龙猫挑选最佳视频资源" labelSide="left" checked={!!f.asst_pick} onChange={(v: boolean) => set('asst_pick', v as Any)} />
              <Toggle label="下载完成后由小龙猫检查并汇报" labelSide="left" checked={!!f.asst_verify} onChange={(v: boolean) => set('asst_verify', v as Any)} />
              <Toggle label="允许小龙猫用我登录的 GitHub 账号提交 Issue / PR" labelSide="left" checked={!!f.asst_allow_github} onChange={(v: boolean) => set('asst_allow_github', v as Any)} />
              <div className="text-xs leading-5 text-[color:var(--text-3)]">连接小龙猫并在社区设置中登录 GitHub 后，可以直接把报错、建议或数据修正需求发给它，由其代为提交 Issue、数据纠错或代码 PR。</div>
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-3">
              <Btn onClick={async () => {
                try {
                  const r = await post('/api/assistant/test', {})
                  showBanner(r.ok ? r.message : '测试失败：' + (r.error || ''))
                } catch { showBanner('测试请求失败') }
              }}>测试小龙猫联动</Btn>
              <span className="text-xs opacity-75">小龙猫会自动上报消息回调地址；未上报时，任务仍会保存在 MCP 待办中。</span>
            </div>
          </>
        )}
      </Panel>

      <div className="dockglass sticky bottom-[calc(96px+env(safe-area-inset-bottom,0px))] z-10 flex items-center gap-3 rounded-full px-3 py-2 md:hidden">
        <Btn material={dirty ? 'tinted' : undefined} disabled={!dirty} className={(dirty ? 'bg-[var(--accent)] text-white ' : 'opacity-45 ') + ''} onClick={save}>保存设置</Btn>
        <span className="text-xs text-[color:var(--text-3)]">{dirty ? '有未保存的修改' : '当前没有需要保存的修改'}</span>
      </div>
      {typeof document !== 'undefined' && createPortal(
        <div className="savebar-wrap">
          <div className="dockglass pointer-events-auto flex h-[60px] items-center rounded-full px-2">
            <Btn material={dirty ? 'tinted' : undefined} disabled={!dirty} className={(dirty ? 'bg-[var(--accent)] text-white ' : 'opacity-45 ') + ''} onClick={save}>保存设置</Btn>
          </div>
        </div>,
        document.body
      )}

      <GlassDialog open={connectDlg} onOpenChange={setConnectDlg}>
        <GlassDialogContent>
          <GlassDialogTitle>连接小龙猫</GlassDialogTitle>
          <GlassDialogDescription>把下面这段话复制，粘贴到小龙猫的对话里发送。小龙猫连上后，这里会自动显示连接状态并出现可用选项。</GlassDialogDescription>
          <div className="mt-2 max-h-48 overflow-auto break-all rounded-[12px] bg-black/[0.04] p-3 text-[11px] leading-5 text-[color:var(--text-3)] dark:bg-white/[0.06]">{connectInfo ? connectInfo.text : '正在获取连接说明…'}</div>
          <GlassDialogFooter>
            <GlassDialogClose>关闭</GlassDialogClose>
            <GlassDialogClose variant="solid" onClick={copyConnect}>复制这段话</GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>


    </div>
  )
}


function MountWizard({ p }: Any) {
  const wiz = p.wiz || { open: false }
  const set = (patch: Any) => p.setWiz((w: Any) => ({ ...w, ...patch }))
  const step = wiz.step || 1
  const cred = wiz.cred || {}

  const invalidName = (wiz.name || '').includes('/')
  const stepNames = ['类型', '名称', '登录', '确认']
  const testAndCreate = async () => {
    const payload: Any = { type: wiz.type, name: wiz.name || undefined, ...cred }
    set({ msg: '测试连接并创建中…' })
    const t = await post('/api/mount/test', payload)
    const tvQuark = wiz.type === 'quark' && t.login_mode === 'tv'
    if (!t.ok && !tvQuark) { set({ msg: '连接失败：' + (t.error || ''), step: 4 }); return }
    const a = await post('/api/mount/add', payload)
    if (!a.ok) { set({ msg: '创建失败：' + (a.error || ''), step: 4 }); return }
    const name = wiz.name || (a.mount && a.mount.name) || ''
    const cl = t.client || (a.mount && a.mount.client) || {}
    const actual = cl.label ? (' · 实际登录端：' + cl.label + (cl.matched === false ? '，与所选端不一致' : '')) : ''
    set({ open: false, mountId: '', msg: '' })
    showBanner('已添加挂载' + (name ? '：' + name : '') + actual + (tvQuark ? '（TV 端登录仅浏览/播放，不支持离线下载；需要离线下载请在挂载向导中重新选择网页扫码）' : ''))
    if (p.loadMounts) p.loadMounts()
  }
  const back = async () => {
    set({ step: Math.max(1, step - 1), msg: '' })
  }
  const startWizardQR = (kind: '115' | 'quark') => {
    p.startQR(kind, kind === '115' ? (wiz.loginApp || 'web') : (wiz.quarkLoginMode || 'web'), () => { testAndCreate() })
  }
  return (
    <GlassDialog open={!!wiz.open} onOpenChange={(o: boolean) => set({ open: o })}>
      <GlassDialogContent>
        <GlassDialogTitle>添加挂载（{step}/4 · {stepNames[step - 1]}）</GlassDialogTitle>
        <GlassDialogDescription>{wiz.msg || '按步骤配置一个存储挂载'}</GlassDialogDescription>
        <div className="mt-3 flex min-h-0 flex-col gap-3 overflow-y-auto">
          {step === 1 && (
            <div className="flex flex-col gap-2">
              {[['115', '115 网盘', '扫码登录后挂载'], ['quark', '夸克网盘', '网页扫码登录，支持离线下载']].map(([k, t, d]) => (
                <button key={k} className={'rounded-2xl border px-4 py-3 text-left text-sm ' + (wiz.type === k ? 'border-sky-400 bg-[var(--accent)]/10' : 'border-current/10')} onClick={() => set({ type: k })}>
                  <div className="font-semibold">{t}</div>
                  <div className="text-xs text-[color:var(--text-3)]">{d}</div>
                </button>
              ))}
            </div>
          )}
          {step === 2 && (
            <Inp placeholder="挂载名称（显示为根目录名）" value={wiz.name || ''} onValueChange={(v: string) => set({ name: v })} clearable={false} />
          )}
          {step === 2 && invalidName && <div role="alert" className="text-sm text-red-500">挂载名称不能包含 /</div>}
          {step === 3 && (
            (
              <>
                {wiz.type === '115' ? (
                  <>
                    <div className="flex min-w-0 flex-col gap-1">
                      <div className="text-xs font-medium opacity-80">登录端</div>
                      <select
                        aria-label="登录端"
                        className={fieldCls + ' appearance-none pr-9'}
                        value={wiz.loginApp || 'web'}
                        onChange={(e: Any) => set({ loginApp: e.target.value })}
                      >
                        {[['web', '网页版'], ['android', '安卓 App'], ['ios', 'iOS App'], ['tv', 'TV 版'], ['wechatmini', '微信小程序'], ['alipaymini', '支付宝小程序'], ['qandroid', '115 青春版']].map(([v, t]) => (
                          <option key={v} value={v}>{t}</option>
                        ))}
                      </select>
                      <div className="text-xs leading-5 text-[color:var(--text-3)]">二维码固定由网页端生成，扫码后按所选登录端绑定账号。</div>
                    </div>
                    <Btn size="sm" onClick={() => startWizardQR('115')}>115 扫码登录</Btn>
                  </>
                ) : (
                  <>
                    <div className="flex min-w-0 flex-col gap-1">
                      <div className="text-xs font-medium opacity-80">登录方式</div>
                      <select
                        aria-label="夸克登录方式"
                        className={fieldCls + ' appearance-none pr-9'}
                        value={wiz.quarkLoginMode || 'web'}
                        onChange={(e: Any) => set({ quarkLoginMode: e.target.value })}
                      >
                        <option value="web">网页版扫码（推荐，支持离线下载）</option>
                        <option value="tv">TV 端扫码（仅浏览/播放，不支持离线下载）</option>
                      </select>
                    </div>
                    <Btn size="sm" onClick={() => startWizardQR('quark')}>{(wiz.quarkLoginMode || 'web') === 'tv' ? '夸克 TV 端扫码登录' : '夸克网页扫码登录'}</Btn>
                    {(wiz.quarkLoginMode || 'web') === 'tv' && (
                      <div role="alert" className="rounded-xl border border-amber-400/40 bg-amber-400/10 px-3 py-2 text-xs leading-5 text-amber-600 dark:text-amber-300">
                        TV 端扫码只返回 access_token/refresh_token，没有网页 Cookie，不能用于离线下载；追番/离线下载请选择“网页版扫码”。
                      </div>
                    )}
                  </>
                )}
                <div className="text-xs text-[color:var(--text-3)]">扫码登录成功后会自动测试连接并创建挂载；夸克离线下载必须使用网页 Cookie（TV 端令牌不支持离线下载）。</div>
              </>
            )
          )}
          {step === 4 && (
            <div className="text-sm opacity-80">
              {(wiz.type === '115' ? '115 网盘（使用已登录账号）' : '夸克网盘（使用已登录账号）')}
              <div className="mt-1 text-xs text-[color:var(--text-3)]">将自动测试连接，成功后创建挂载并关闭窗口。</div>
            </div>
          )}
        </div>
        <GlassDialogFooter>
          {step > 1 ? <Btn size="sm" onClick={back}>上一步</Btn> : null}
          {step < 4 ? <Btn disabled={step === 2 && invalidName} size="sm" material="tinted" className="bg-[var(--accent)] text-white" onClick={() => set({ step: step + 1, msg: '' })}>下一步</Btn> : null}
          {step === 4 && <Btn size="sm" material="tinted" className="bg-[var(--accent)] text-white" onClick={testAndCreate}>测试并创建</Btn>}
          <Btn size="sm" onClick={() => set({ open: false })}>取消</Btn>
        </GlassDialogFooter>
      </GlassDialogContent>
    </GlassDialog>
  )
}
