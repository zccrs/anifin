import { useEffect, useMemo, useRef, useState } from 'react'
import { GlassButton, GlassTabs, GlassCard, GlassBadge } from './components/liquid-glass'
import { GlassSelect } from './components/liquid-glass/glass-select'
import { GlassInput } from './components/liquid-glass/glass-input'
import {
  GlassDialog, GlassDialogTrigger, GlassDialogContent, GlassDialogTitle,
  GlassDialogDescription, GlassDialogFooter, GlassDialogClose,
} from './components/liquid-glass/glass-dialog'
import {
  GlassDropdownMenu, GlassDropdownMenuTrigger, GlassDropdownMenuContent, GlassDropdownMenuItem,
} from './components/liquid-glass/glass-dropdown-menu'
import { Checkbox } from './components/liquid-glass/controls/Checkbox'
import { Switch } from './components/liquid-glass/controls/Switch'

type Any = any

async function api(path: string, opt?: Any): Promise<Any> {
  try {
    const r = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...(opt || {}) })
    return await r.json()
  } catch (e) {
    return { ok: false, error: String(e) }
  }
}
const post = (path: string, body: Any) => api(path, { method: 'POST', body: JSON.stringify(body || {}) })

const I = {
  bell: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" /><path d="M13.7 21a2 2 0 0 1-3.4 0" /></svg>,
  theme: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M20.5 14.5A8.5 8.5 0 1 1 9.5 3.5a6.6 6.6 0 0 0 11 11z" /></svg>,
  refresh: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M21 12a9 9 0 1 1-2.6-6.4" /><path d="M21 3v6h-6" /></svg>,
  jf: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round"><path d="M11.1 4.1a1.05 1.05 0 0 1 1.8 0l7.6 13.6a1.05 1.05 0 0 1-.9 1.56H4.4a1.05 1.05 0 0 1-.9-1.56z" /><path d="M12 11.1 14.1 15h-4.2z" fill="currentColor" stroke="none" /></svg>,
  home: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M3 10.5 12 3l9 7.5" /><path d="M5.5 9.2V20h13V9.2" /></svg>,
  follow: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="m12 3.8 2.5 5.1 5.6.8-4.1 4 1 5.6-5-2.7-5 2.7 1-5.6-4.1-4 5.6-.8z" /></svg>,
  downloads: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M12 4v10.5" /><path d="m7.8 10.4 4.2 4.2 4.2-4.2" /><path d="M4.5 19.5h15" /></svg>,
  storage: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M3 7.5a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" /></svg>,
  settings: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" /></svg>,
  logs: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M4 6h16M4 12h16M4 18h10" /></svg>,
  help: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="9" /><path d="M9.5 9.3a2.5 2.5 0 1 1 3.6 2.2c-.7.4-1.1.9-1.1 1.7" /><circle cx="12" cy="17" r=".6" fill="currentColor" /></svg>,
  about: <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="9" /><path d="M12 11v6" /><circle cx="12" cy="7.6" r=".6" fill="currentColor" /></svg>,
}

function quarterOf(w: Any): string {
  const m = /(\d{4})年-(冬季番|春季番|夏季番|秋季番)/.exec((w && w.path) || '')
  return m ? m[1] + '年-' + m[2] : ''
}
function qkey(q: string): number {
  const m = /(\d{4})年-(冬季番|春季番|夏季番|秋季番)/.exec(q || '')
  if (!m) return 0
  const sm: Any = { 冬季番: 1, 春季番: 4, 夏季番: 7, 秋季番: 10 }
  return parseInt(m[1], 10) * 100 + (sm[m[2]] || 0)
}
function posterUrl(w: Any): string {
  if (w.poster_cache) return '/api/poster?id=' + encodeURIComponent(w.id)
  if (!w.path) return ''
  return '/api/img?path=' + encodeURIComponent(w.path + '/' + (w.poster || 'poster.jpg'))
}

export default function App() {
  const [cfg, setCfg] = useState<Any>(null)
  const [works, setWorks] = useState<Any[]>([])
  const [quarter, setQuarter] = useState<string | null>(null)
  const [page, setPage] = useState<string>('home')
  const [cur, setCur] = useState<Any>(null)
  const [follow, setFollow] = useState<Any[]>([])
  const [theme, setTheme] = useState<string>(() => localStorage.getItem('anifin_theme') || 'dark')
  const [notes, setNotes] = useState<Any[]>([])
  const [chOpen, setChOpen] = useState(false)
  const [chTarget, setChTarget] = useState<Any>(null)
  const [chans, setChans] = useState<string[]>([])
  const [chSel, setChSel] = useState<string[]>([])
  const [dl, setDl] = useState<Any>({ tasks: [], history: [] })
  const [mounts, setMounts] = useState<Any[]>([])
  const [logs, setLogs] = useState<string[]>([])
  const [heroIdx, setHeroIdx] = useState(0)

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme)
    localStorage.setItem('anifin_theme', theme)
  }, [theme])

  const boot = async () => {
    const [st, lib, fl, nt] = await Promise.all([api('/api/state'), api('/api/library'), api('/api/follow'), api('/api/notifications')])
    if (st && st.ok) setCfg(st.config || {})
    if (lib && lib.ok) setWorks(lib.works || [])
    if (fl && fl.ok) setFollow(fl.follow || [])
    if (nt && nt.ok) setNotes(nt.items || [])
  }
  useEffect(() => { boot() }, [])

  const quarters = useMemo(() => {
    const set = new Set<string>()
    works.forEach((w) => { const q = quarterOf(w); if (q) set.add(q) })
    return Array.from(set).sort((a, b) => qkey(b) - qkey(a))
  }, [works])
  useEffect(() => { if (!quarter && quarters.length) setQuarter(quarters[0]) }, [quarters])

  const qw = useMemo(() => works.filter((w) => quarterOf(w) === quarter).sort((a, b) => (b.updated || 0) - (a.updated || 0)), [works, quarter])
  const list = qw.length ? qw : works
  const heroPool = useMemo(() => {
    const withImg = list.filter((w) => w.has_poster || w.poster)
    const fan = withImg.filter((w) => w.has_fanart)
    return (fan.length ? fan.concat(withImg.filter((w) => !w.has_fanart)) : withImg).slice(0, 8)
  }, [list])
  useEffect(() => { setHeroIdx(0) }, [quarter])
  useEffect(() => {
    if (heroPool.length < 2) return
    const t = setInterval(() => setHeroIdx((i) => (i + 1) % heroPool.length), 6000)
    return () => clearInterval(t)
  }, [heroPool.length])

  const openDetail = async (id: string) => {
    setPage('detail')
    setCur(null)
    const d = await api('/api/work?id=' + encodeURIComponent(id))
    if (d && d.ok) setCur(d.work)
  }
  const openChannel = async (w: Any) => {
    setChTarget(w); setChOpen(true)
    const d = await api('/api/channels')
    const cs = (d && d.channels) || []
    setChans(cs.map((c: Any) => c.id))
    setChSel(['mikan'])
  }
  const startFollow = async () => {
    if (!chTarget) return
    await post('/api/follow/start', { id: chTarget.id, name: chTarget.title, channels: chSel })
    setChOpen(false)
    const fl = await api('/api/follow'); if (fl.ok) setFollow(fl.follow || [])
  }
  const removeFollow = async (id: string) => {
    await post('/api/follow/remove', { id })
    const fl = await api('/api/follow'); if (fl.ok) setFollow(fl.follow || [])
  }
  const goPage = (p: string) => {
    setPage(p)
    if (p === 'downloads') api('/api/downloads').then((d) => d.ok && setDl(d))
    if (p === 'storage') api('/api/mounts').then((d) => d.ok && setMounts(d.mounts || []))
    if (p === 'logs') api('/api/state').then((d) => d.ok && setLogs(d.logs || []))
    if (p === 'follow') api('/api/follow').then((d) => d.ok && setFollow(d.follow || []))
  }

  const tabs = [
    { value: 'home', label: '首页', icon: I.home },
    { value: 'follow', label: '追番', icon: I.follow },
    { value: 'downloads', label: '下载', icon: I.downloads },
    { value: 'storage', label: '存储', icon: I.storage },
    { value: 'settings', label: '设置', icon: I.settings },
  ]

  const hero = heroPool[heroIdx] || null

  return (
    <div className="min-h-screen w-full">
      {/* 顶栏 */}
      <header className="fixed inset-x-0 top-0 z-40 flex items-center gap-2 px-3 py-2" style={{ background: 'transparent' }}>
        <img src="/brand.png" alt="Anifin" className="size-8 rounded-full object-cover drop-shadow" />
        <div className="w-40">
          <GlassSelect
            label=""
            value={quarter}
            onValueChange={(v) => setQuarter(v)}
            options={quarters.map((q) => ({ value: q, label: q.replace('年-', '年 ') }))}
            placeholder="季度"
            className="!w-40 [&>label]:hidden [&_button]:h-9 [&_button]:px-3 [&_button]:text-[13px]"
          />
        </div>
        <div className="ml-auto flex items-center gap-1">
          <GlassButton size="sm" className="size-9 !px-0" aria-label="通知" onClick={() => api('/api/notifications').then((d) => d.ok && setNotes(d.items || []))}>{I.bell}</GlassButton>
          {cfg && cfg.jellyfin && cfg.jellyfin.url ? (
            <GlassButton size="sm" className="size-9 !px-0" aria-label="打开 Jellyfin" onClick={() => api('/api/jellyfin/autologin').then((d) => { if (d.ok) { localStorage.setItem('jellyfin_credentials', JSON.stringify({ Servers: [{ DateLastAccessed: Date.now(), LastConnectionMode: 2, ManualAddress: location.origin + '/jellyfin', manualAddressOnly: true, Name: d.serverName || 'Jellyfin', Id: d.serverId, LocalAddress: '', AccessToken: d.token, UserId: d.userId }] })); window.open('/jellyfin/web/', '_blank') } })}>{I.jf}</GlassButton>
          ) : null}
          <GlassButton size="sm" className="size-9 !px-0" aria-label="切换主题" onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}>{I.theme}</GlassButton>
          <GlassButton size="sm" className="size-9 !px-0" aria-label="刷新媒体库" onClick={() => api('/api/library?force=1').then((d) => d.ok && setWorks(d.works || []))}>{I.refresh}</GlassButton>
        </div>
      </header>

      {/* 内容 */}
      <main className="mx-auto w-full max-w-[1240px] px-3 pb-28 pt-14 md:px-6">
        {page === 'home' && (
          <>
            {hero && (
              <div className="relative mb-4 h-[58vh] max-h-[540px] w-full overflow-hidden rounded-3xl" onClick={() => openDetail(hero.id)}>
                <img src={posterUrl(hero)} alt="" className="absolute inset-0 size-full object-cover" style={{ objectPosition: 'center 22%' }} />
                <div className="absolute inset-0" style={{ background: 'linear-gradient(180deg, rgba(0,0,0,0) 30%, rgba(0,0,0,.35) 55%, rgba(0,0,0,.78) 82%, var(--bg) 100%)' }} />
                <div className="absolute inset-x-0 bottom-12 flex flex-col items-center gap-2 px-4 text-center">
                  <h1 className="text-2xl font-bold text-white drop-shadow-lg">{hero.title}</h1>
                  <div className="flex items-center gap-2">
                    {parseFloat(hero.rating) > 0 && <GlassBadge>{'★ ' + hero.rating}</GlassBadge>}
                    <span className="text-xs text-white/90 drop-shadow">{hero.year}</span>
                  </div>
                </div>
                <div className="absolute inset-x-0 bottom-4 flex justify-center gap-1.5">
                  {heroPool.map((_, i) => (
                    <span key={i} onClick={(e) => { e.stopPropagation(); setHeroIdx(i) }} className="h-2 cursor-pointer rounded-full transition-all" style={{ width: i === heroIdx ? 18 : 8, background: i === heroIdx ? '#fff' : 'rgba(255,255,255,.4)' }} />
                  ))}
                </div>
              </div>
            )}
            <div className="grid grid-cols-3 gap-2 md:grid-cols-6">
              {list.map((w) => (
                <GlassCard key={w.id} className="cursor-pointer overflow-hidden !rounded-2xl p-0" onClick={() => openDetail(w.id)}>
                  <div className="relative aspect-[2/3] w-full overflow-hidden bg-white/5">
                    {w.has_poster ? <img src={posterUrl(w)} loading="lazy" alt="" className="size-full object-cover" /> : <div className="flex size-full items-center justify-center text-lg font-bold opacity-60">{(w.title || '?').slice(0, 1)}</div>}
                    {(parseInt(w.episodes, 10) || 0) > 0 && <span className="absolute left-1.5 top-1.5 rounded-md bg-black/60 px-1.5 py-0.5 text-[10px] text-white">{w.episodes} 集</span>}
                    {parseFloat(w.rating) > 0 && <span className="absolute right-1.5 top-1.5 rounded-md bg-amber-400 px-1.5 py-0.5 text-[10px] font-bold text-black">{'★ ' + w.rating}</span>}
                  </div>
                  <div className="px-2 py-1.5">
                    <div className="truncate text-xs font-semibold">{w.title}</div>
                    <div className="truncate text-[10px] opacity-60">{w.year}</div>
                  </div>
                </GlassCard>
              ))}
            </div>
          </>
        )}

        {page === 'detail' && cur && (
          <div className="grid gap-4 md:grid-cols-[220px_1fr]">
            <GlassCard className="overflow-hidden p-0">
              <div className="aspect-[2/3] w-full overflow-hidden bg-white/5">
                {cur.has_poster ? <img src={posterUrl(cur)} alt="" className="size-full object-cover" /> : <div className="flex size-full items-center justify-center text-3xl font-bold opacity-50">{(cur.title || '?').slice(0, 1)}</div>}
              </div>
            </GlassCard>
            <div className="flex flex-col gap-3">
              <GlassCard className="p-4">
                <h1 className="text-2xl font-bold">{cur.title}</h1>
                <div className="mt-1 flex flex-wrap items-center gap-2 text-xs opacity-70">
                  {cur.year && <span>{cur.year}</span>}
                  {parseFloat(cur.rating) > 0 && <GlassBadge>{'★ ' + cur.rating}</GlassBadge>}
                  {cur.episodes ? <span>{cur.episodes} 集</span> : null}
                  {(cur.genres || []).length ? <span>{(cur.genres || []).join(' / ')}</span> : null}
                </div>
                <p className="mt-3 whitespace-pre-wrap text-sm leading-7 opacity-85">{(cur.plot || '暂无简介').slice(0, 800)}</p>
                <div className="mt-4 flex flex-wrap gap-2">
                  <GlassButton material="tinted" className="bg-sky-500 text-white" onClick={() => openChannel(cur)}>开始追番</GlassButton>
                  <GlassButton onClick={() => api('/api/meta/refresh_work', { method: 'POST', body: JSON.stringify({ id: cur.id }) })}>刷新元数据</GlassButton>
                  <GlassButton onClick={() => goPage('home')}>返回媒体库</GlassButton>
                </div>
              </GlassCard>
              <GlassCard className="p-4">
                <div className="mb-2 text-sm font-semibold">剧集</div>
                <div className="flex flex-col gap-1.5">
                  {(cur.seasons || []).flatMap((s: Any) => {
                    const eps = s.episodes || (s.eps || []).map((x: Any) => ({ ep: Array.isArray(x) ? x[0] : x.ep, name: Array.isArray(x) ? x[1] : x.name }))
                    return eps.map((e: Any) => (
                      <div key={s.season + '-' + e.ep} className="flex items-center gap-3 rounded-xl bg-white/5 px-3 py-2 text-sm">
                        <span className="w-10 font-bold text-sky-400">{'E' + String(e.ep).padStart(2, '0')}</span>
                        <span className="truncate">{e.name || ''}</span>
                      </div>
                    ))
                  })}
                </div>
              </GlassCard>
            </div>
          </div>
        )}

        {page === 'follow' && (
          <div>
            <h2 className="mb-3 text-lg font-bold">我在追的（{follow.length}）</h2>
            {follow.length === 0 && <GlassCard className="p-6 text-center text-sm opacity-70">还没有追番。去媒体库点进作品，点「开始追番」吧。</GlassCard>}
            <div className="grid grid-cols-3 gap-2 md:grid-cols-6">
              {follow.map((f) => {
                const w = works.find((x) => String(x.id) === String(f.id)) || { id: f.id, title: f.name || f.id }
                return (
                  <GlassCard key={f.id} className="overflow-hidden !rounded-2xl p-0">
                    <div className="relative aspect-[2/3] cursor-pointer overflow-hidden bg-white/5" onClick={() => openDetail(f.id)}>
                      {w.has_poster ? <img src={posterUrl(w)} alt="" className="size-full object-cover" /> : <div className="flex size-full items-center justify-center text-lg font-bold opacity-60">{(w.title || '?').slice(0, 1)}</div>}
                    </div>
                    <div className="flex items-center gap-1 px-2 py-1.5">
                      <div className="min-w-0 flex-1 truncate text-xs font-semibold">{w.title}</div>
                      <GlassButton size="sm" className="!h-6 !px-2 !text-[10px]" onClick={() => removeFollow(f.id)}>移除</GlassButton>
                    </div>
                  </GlassCard>
                )
              })}
            </div>
          </div>
        )}

        {page === 'downloads' && (
          <div className="flex flex-col gap-3">
            <GlassCard className="p-4">
              <div className="flex items-center justify-between">
                <div className="text-sm font-semibold">下载引擎</div>
                <GlassButton size="sm" material="tinted" className="bg-sky-500 text-white" onClick={() => post('/api/engine/run', {})}>立即检查更新</GlassButton>
              </div>
              <div className="mt-2 text-xs opacity-70">任务 {((dl && dl.tasks) || []).length} 个 · 历史 {((dl && dl.history) || []).length} 条</div>
            </GlassCard>
            <GlassCard className="p-4">
              <div className="mb-2 text-sm font-semibold">下载历史</div>
              {((dl && dl.history) || []).slice(0, 30).map((h: Any, i: number) => (
                <div key={i} className="flex items-center gap-2 border-b border-white/5 py-2 text-xs">
                  <span className="flex-1 truncate">{h.title || h.name || JSON.stringify(h).slice(0, 60)}</span>
                  <span className="opacity-60">{h.status || h.state || ''}</span>
                </div>
              ))}
              {(!dl || !(dl.history || []).length) && <div className="text-xs opacity-60">暂无记录</div>}
            </GlassCard>
          </div>
        )}

        {page === 'storage' && (
          <GlassCard className="p-4">
            <div className="mb-2 text-sm font-semibold">已挂载存储（{mounts.length}）</div>
            {mounts.map((m: Any) => (
              <div key={m.id} className="flex items-center gap-2 border-b border-white/5 py-2 text-sm">
                <span className="font-medium">{m.name}</span>
                <span className="text-xs opacity-60">{m.type}</span>
              </div>
            ))}
            {mounts.length === 0 && <div className="text-xs opacity-60">还没有挂载，去设置里添加 115 / 夸克 / WebDAV</div>}
          </GlassCard>
        )}

        {page === 'settings' && cfg && <Settings cfg={cfg} setCfg={setCfg} theme={theme} setTheme={setTheme} />}

        {page === 'logs' && (
          <GlassCard className="p-4">
            <div className="mb-2 text-sm font-semibold">应用日志</div>
            <pre className="max-h-[60vh] overflow-auto whitespace-pre-wrap text-[11px] leading-5 opacity-80">{logs.join('\n') || '暂无日志'}</pre>
          </GlassCard>
        )}
        {page === 'help' && (
          <GlassCard className="p-5 text-sm leading-7">
            <h2 className="mb-2 text-lg font-bold">帮助</h2>
            <p>Anifin 是懒猫微服上的追番管家：媒体库浏览、季度筛选、追番、离线下载（115/夸克）、Jellyfin 联动。</p>
            <p className="mt-2 opacity-80">在首页点头像/季度选择切换季度；点海报进详情；「开始追番」后引擎会定时检查新集。</p>
          </GlassCard>
        )}
        {page === 'about' && (
          <GlassCard className="p-5 text-sm leading-7">
            <h2 className="mb-2 text-lg font-bold">关于 Anifin</h2>
            <p>版本 1.0 · 懒猫应用 cloud.lazycat.app.anifin</p>
            <p className="mt-2 opacity-70">前端使用 Liquid Glass 控件库（bilalgursen/liquid-glass，MIT）。</p>
          </GlassCard>
        )}
      </main>

      {/* 底栏导航 */}
      <nav className="fixed inset-x-3 bottom-3 z-40 flex justify-center">
        <GlassTabs
          aria-label="主导航"
          size="lg"
          className="max-w-full [&_[role=radio]]:!px-2 [&_[role=radio]]:!gap-1 [&_[role=radio]]:!text-[11px] [&_svg]:!size-4"
          value={tabs.some((t) => t.value === page) ? page : 'home'}
          onValueChange={(v) => goPage(v)}
          options={tabs.map((t) => ({ value: t.value, label: t.label, icon: t.icon }))}
        />
      </nav>

      {/* 追番渠道弹窗 */}
      <GlassDialog open={chOpen} onOpenChange={setChOpen}>
        <GlassDialogContent>
          <GlassDialogTitle>选择追番渠道</GlassDialogTitle>
          <GlassDialogDescription>{chTarget ? chTarget.title : ''}</GlassDialogDescription>
          <div className="mt-3 flex flex-col gap-2">
            {['mikan', 'nyaa', 'bilibili'].filter((c) => chans.includes(c) || c === 'mikan').map((c) => (
              <Checkbox key={c} label={c} checked={chSel.includes(c)} onChange={(v: boolean) => setChSel((s) => (v ? Array.from(new Set([...s, c])) : s.filter((x) => x !== c)))} />
            ))}
          </div>
          <GlassDialogFooter>
            <GlassDialogClose>取消</GlassDialogClose>
            <GlassDialogClose variant="solid" onClick={startFollow}>开始追番</GlassDialogClose>
          </GlassDialogFooter>
        </GlassDialogContent>
      </GlassDialog>
    </div>
  )
}

function Settings({ cfg, setCfg, theme, setTheme }: Any) {
  const [f, setF] = useState<Any>(() => ({
    meta_dir: cfg.meta_dir || '', public_base: cfg.public_base || '',
    jf_url: (cfg.jellyfin || {}).url || '', jf_key: '', jf_uid: (cfg.jellyfin || {}).user_id || '',
    tmdb: '', omdb: '', bgm: '',
    hook: (cfg.notify || {}).webhook || '', bark: (cfg.notify || {}).bark || '',
    tgtok: (cfg.notify || {}).telegram_token || '', tgchat: (cfg.notify || {}).telegram_chat || '',
    ai_url: (cfg.hermes || {}).base_url || '', ai_key: '',
  }))
  const set = (k: string, v: string) => setF((o: Any) => ({ ...o, [k]: v }))
  const [msg, setMsg] = useState('')
  const save = async () => {
    const p: Any = {
      meta_dir: f.meta_dir, public_base: f.public_base,
      jellyfin: { url: f.jf_url, user_id: f.jf_uid },
      notify: { enabled: true, webhook: f.hook, bark: f.bark, telegram_token: f.tgtok, telegram_chat: f.tgchat },
      hermes: { base_url: f.ai_url },
    }
    if (f.jf_key) p.jellyfin.api_key = f.jf_key
    if (f.tmdb) p.tmdb = { api_key: f.tmdb }
    if (f.omdb) p.omdb = { api_key: f.omdb }
    if (f.bgm) p.bangumi = { token: f.bgm }
    if (f.ai_key) p.hermes.api_key = f.ai_key
    const r = await post('/api/config', p)
    setMsg(r.ok ? '已保存' : '保存失败')
    if (r.ok) setCfg(r.config)
  }
  const Row = ({ label, k, ph, secret }: Any) => (
    <div className="flex flex-col gap-1">
      <div className="text-xs font-medium opacity-80">{label}</div>
      <GlassInput placeholder={ph || ''} value={f[k]} onValueChange={(v: string) => set(k, v)} clearable={false} />
    </div>
  )
  return (
    <div className="flex flex-col gap-4">
      <GlassCard className="p-4">
        <div className="mb-3 text-base font-bold">基础设置</div>
        <div className="grid gap-3 md:grid-cols-2">
          <Row label="元数据目录（本地）" k="meta_dir" />
          <Row label="对外访问地址" k="public_base" ph="https://..." />
        </div>
        <div className="mt-4 flex items-center gap-3">
          <div className="text-sm font-medium">深色模式</div>
          <Switch checked={theme === 'dark'} onChange={(v: boolean) => setTheme(v ? 'dark' : 'light')} />
        </div>
      </GlassCard>
      <GlassCard className="p-4">
        <div className="mb-3 text-base font-bold">媒体服务：Jellyfin</div>
        <div className="grid gap-3 md:grid-cols-2">
          <Row label="Jellyfin 地址" k="jf_url" ph="http://...:8096/jellyfin" />
          <Row label="API Key（留空不改）" k="jf_key" ph="***已配置***" />
          <Row label="用户 ID" k="jf_uid" />
        </div>
      </GlassCard>
      <GlassCard className="p-4">
        <div className="mb-3 text-base font-bold">通知渠道</div>
        <div className="grid gap-3 md:grid-cols-2">
          <Row label="Webhook" k="hook" ph="https://..." />
          <Row label="Bark" k="bark" ph="https://api.day.app/..." />
          <Row label="Telegram Bot Token" k="tgtok" />
          <Row label="Telegram Chat ID" k="tgchat" />
        </div>
        <div className="mt-3">
          <GlassButton size="sm" onClick={() => post('/api/notifications/test', {}).then((r) => setMsg(r.ok ? '已发送测试通知' : '发送失败'))}>发送测试</GlassButton>
        </div>
      </GlassCard>
      <GlassCard className="p-4">
        <div className="mb-3 text-base font-bold">元数据与评分源（可选）</div>
        <div className="grid gap-3 md:grid-cols-3">
          <Row label="TMDB API Key" k="tmdb" />
          <Row label="OMDb API Key" k="omdb" />
          <Row label="Bangumi Token" k="bgm" />
        </div>
      </GlassCard>
      <GlassCard className="p-4">
        <div className="mb-3 text-base font-bold">AI 设置（可选）</div>
        <div className="grid gap-3 md:grid-cols-2">
          <Row label="接口地址（Base URL）" k="ai_url" ph="https://api.example.com/v1" />
          <Row label="API Key（留空不改）" k="ai_key" />
        </div>
      </GlassCard>
      <div className="flex items-center gap-3">
        <GlassButton material="tinted" className="bg-sky-500 text-white" onClick={save}>保存设置</GlassButton>
        {msg && <span className="text-sm opacity-80">{msg}</span>}
      </div>
    </div>
  )
}
