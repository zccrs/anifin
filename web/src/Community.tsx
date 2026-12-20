import { useEffect, useRef, useState, type ReactNode } from 'react'

export function CorrectionTarget({ children, label, onCorrect, className = '' }: {
  children: ReactNode, label: string, onCorrect: () => void, className?: string
}) {
  const [menu, setMenu] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const origin = useRef<[number, number] | null>(null)
  const held = useRef(false)
  const cancel = () => { if (timer.current) clearTimeout(timer.current); timer.current = null; origin.current = null }
  useEffect(() => () => { if (timer.current) clearTimeout(timer.current) }, [])
  return <div className={'group/correction relative ' + className}
    onPointerDown={e => {
      if (e.pointerType === 'mouse' || (e.target as HTMLElement).closest('button[data-correction]')) return
      held.current = false; origin.current = [e.clientX, e.clientY]
      timer.current = setTimeout(() => { held.current = true; setMenu(true) }, 550)
    }}
    onPointerMove={e => {
      if (origin.current && Math.hypot(e.clientX - origin.current[0], e.clientY - origin.current[1]) > 12) cancel()
    }}
    onPointerUp={cancel} onPointerCancel={cancel} onPointerLeave={cancel}
    onClickCapture={e => {
      if (held.current) {
        held.current = false
        if ((e.target as HTMLElement).closest('[data-correction]')) return
        e.preventDefault(); e.stopPropagation()
      }
    }}
    onContextMenu={e => { e.preventDefault(); if (origin.current) held.current = true; cancel(); setMenu(true) }}
    onKeyDown={e => { if (e.key === 'Escape') setMenu(false) }}>
    {children}
    {menu && <button data-correction className="fixed inset-0 z-[89] cursor-default" aria-label="关闭纠错菜单"
      onClick={() => { held.current = false; setMenu(false) }} />}
    <button data-correction title={'纠错 · ' + label} aria-label={'纠错 · ' + label}
      className={'absolute right-1 top-1 z-[90] rounded-lg bg-[var(--accent)] px-2 py-1 text-xs text-white shadow transition-opacity ' +
        (menu ? 'opacity-100' : 'opacity-0 group-hover/correction:opacity-100 focus:opacity-100')}
      onClick={() => { held.current = false; setMenu(false); onCorrect() }}>{menu ? '纠错 · ' + label : '纠错'}</button>
  </div>
}

type Data = any
async function request(action: string, body?: Data): Promise<Data> {
  try {
    const r = await fetch('/api/community/' + action, body === undefined ? {} : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    })
    return await r.json()
  } catch { return { ok: false, error: '无法连接 Anifin' } }
}
const btn = 'rounded-xl border border-current/20 px-3 py-2 text-sm hover:bg-current/10 disabled:opacity-40'
const input = 'w-full rounded-xl border border-current/20 bg-transparent px-3 py-2 text-sm'
const err = (r: Data) => r.error || '操作失败'

async function copyText(value: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(value); return true } catch {}
  const el = document.createElement('textarea')
  el.value = value; el.style.position = 'fixed'; el.style.opacity = '0'
  document.body.appendChild(el); el.select()
  try { return document.execCommand('copy') } catch { return false } finally { el.remove() }
}

export function CommunitySettings() {
  const [s, setS] = useState<Data>({})
  const [cid, setCid] = useState('')
  const [flow, setFlow] = useState<Data>(null)
  const [message, setMessage] = useState('')
  const [newDialog, setNewDialog] = useState(false)
  const [starDialog, setStarDialog] = useState(false)
  const [starring, setStarring] = useState(false)
  const [starError, setStarError] = useState('')
  const refresh = async () => {
    const r = await request('status')
    setS(r)
    setCid(r.client_id || '')
    if (r.connected && r.star_prompt) setStarDialog(true)
  }
  const dismissStar = async () => {
    setStarring(true)
    const r = await request('star-dismiss', {})
    setStarring(false)
    if (r.ok) setStarDialog(false)
    else setStarError(err(r))
  }
  useEffect(() => { refresh() }, [])
  useEffect(() => {
    if (!flow) return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const expires = Date.now() + (flow.expires_in || 900) * 1000
    const poll = async () => {
      if (Date.now() >= expires) { setMessage('授权已过期，请重新登录'); setFlow(null); return }
      const r = await request('poll', { flow: flow.flow })
      if (!live) return
      if (!r.ok && /无法访问 GitHub|GitHub 暂时不可用|无法连接 Anifin/.test(err(r))) {
        setMessage('网络暂时不可用，正在重试')
        timer = setTimeout(poll, Math.max(5, flow.interval || 5) * 1000); return
      }
      if (!r.ok) { setMessage(err(r)); setFlow(null); return }
      if (r.state === 'connected') { setFlow(null); setMessage('GitHub 已连接'); setStarDialog(true); refresh(); return }
      timer = setTimeout(poll, (r.interval || 5) * 1000)
    }
    timer = setTimeout(poll, (flow.interval || 5) * 1000)
    return () => { live = false; clearTimeout(timer) }
  }, [flow])
  const act = async (action: string, body: Data) => {
    const r = await request(action, body)
    setMessage(r.ok ? '操作成功' : err(r))
    if (r.ok) await refresh()
  }
  return <section id="set-community" className="rounded-2xl border border-current/15 p-4">
    <h2 className="mb-2 text-lg font-semibold">GitHub 社区</h2>
    <p className="mb-3 text-sm opacity-75">连接 GitHub 后可报告错误、提交元数据 PR。贡献将公开到 zccrs/anifin-meta。</p>
    {s.error && <p className="text-sm">{s.error}</p>}
    <details className="mb-3 text-sm">
      <summary className="cursor-pointer">管理员配置 GitHub OAuth App</summary>
      <p className="my-2 opacity-75">在 GitHub 注册 OAuth App 并启用 Device Flow，填写公开 Client ID。授权请求 public_repo 权限，可读写公开仓库。</p>
      <a className="underline" href="https://github.com/settings/applications/new" target="_blank" rel="noreferrer">注册 OAuth App</a>
      <div className="mt-2 flex gap-2"><input className={input} value={cid} onChange={e => setCid(e.target.value)} placeholder="Client ID" />
        <button className={btn} onClick={() => act('configure', { client_id: cid })}>保存</button></div>
    </details>
    {flow ? (
      <div className="space-y-2 text-sm">
        <p>在 GitHub 授权页面输入验证码</p><strong className="text-xl tracking-widest">{flow.user_code}</strong>
        <div className="flex flex-wrap gap-2">
          <a href={flow.verification_uri} target="_blank" rel="noopener noreferrer" className={btn}>用浏览器打开 GitHub</a>
          <button className={btn} onClick={async () => setMessage(await copyText(flow.verification_uri) ? '授权链接已复制' : '复制失败，请手动选择链接')}>复制授权链接</button>
          <button className={btn} onClick={async () => setMessage(await copyText(flow.user_code) ? '验证码已复制' : '请手动选择验证码')}>复制验证码</button>
        </div>
        <input aria-label="GitHub 授权链接" readOnly className={input} value={flow.verification_uri} onFocus={e => e.currentTarget.select()} />
        <p className="opacity-70">若客户端未打开系统浏览器，请复制链接后在浏览器中打开。</p>
        <button className={btn} onClick={() => setFlow(null)}>取消</button>
      </div>
    ) : (
      <>
        {s.connected && <>
          <p className="mb-2 text-sm">已连接：{s.login}</p>
          <label className="mb-2 flex items-center gap-2 text-sm"><input type="checkbox" checked={!!s.mcp_enabled}
            onChange={e => act('bind-mcp', { enabled: e.target.checked })} />允许小龙猫使用此账号提交社区贡献</label>
        </>}
        <div className="mb-3 mt-2 flex flex-wrap items-center gap-2">
          {s.connected
            ? <button className={btn} onClick={() => act('disconnect', {})}>断开 GitHub</button>
            : <button className={btn} onClick={async () => {
                const r = await request('start', {}); if (r.ok) { setFlow(r); setMessage('') } else setMessage(err(r))
              }}>连接 GitHub</button>}
          <button className={btn} onClick={() => setNewDialog(true)}>新增元数据贡献</button>
        </div>
      </>
    )}
    {newDialog && <ContributionDialog onClose={() => setNewDialog(false)} onConnect={() => {
      setNewDialog(false); setTimeout(() => document.getElementById('set-community')?.scrollIntoView({ behavior: 'smooth' }), 50)
    }} />}
    {starDialog && <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black/45 p-4"
      onKeyDown={e => { if (e.key === 'Escape' && !starring) dismissStar() }}>
      <div role="dialog" aria-modal="true" aria-labelledby="star-title"
        className="w-full max-w-sm rounded-2xl border border-[color:var(--hairline)] bg-[var(--surface)] p-5 text-[#1d1d1f] shadow-[0_18px_48px_rgba(0,0,0,.28)] dark:text-[#e8ecf5]">
        <h3 id="star-title" className="mb-2 text-lg font-semibold">支持 Anifin</h3>
        <p className="mb-4 text-sm">喜欢 Anifin 吗？点击后将使用你刚连接的 GitHub 账号为 zccrs/anifin 添加 Star。</p>
        {starError && <p role="alert" className="mb-2 text-sm">{starError}</p>}
        <div className="flex justify-end gap-2">
          <button autoFocus className={btn} disabled={starring} onClick={dismissStar}>暂时跳过</button>
          <button className={btn} disabled={starring} onClick={async () => {
            setStarring(true)
            const r = await request('star', {})
            setStarring(false)
            if (r.ok) { setStarDialog(false); setMessage('感谢你的 Star') }
            else { setStarError(err(r)) }
          }}>{starring ? '正在添加…' : '给 Anifin 加 Star'}</button>
        </div>
      </div>
    </div>}
    {message && <p role="status" className="mt-2 text-sm">{message}</p>}
  </section>
}

type Any = any

function targetInfo(work: Any) {
  const t = (work && work.contributionTarget) || {}
  const labels: Any = { poster: '作品海报', work: '作品资料', episode: '分集信息', source: '视频来源', other: '作品信息' }
  const ep = t.kind === 'episode' ? 'S' + String(t.season).padStart(2, '0') + 'E' + String(t.episode).padStart(2, '0') : ''
  return { kind: t.kind || 'other', label: labels[t.kind] || '作品信息', ep }
}

export function ReportIssueDialog({ work, onClose, onConnect }: { work?: Any, onClose: () => void, onConnect?: () => void }) {
  const [connected, setConnected] = useState<boolean | null>(null)
  const [intro, setIntro] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState('')
  useEffect(() => { request('status').then(r => setConnected(!!r.connected)) }, [])
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy) onClose() }
    window.addEventListener('keydown', key); return () => window.removeEventListener('keydown', key)
  }, [busy, onClose])
  const info = targetInfo(work)
  const submit = async () => {
    const text = intro.trim()
    if (!text) { setMessage('请填写错误介绍'); return }
    setBusy(true); setMessage('')
    try {
      const title = ('纠错：' + (work?.title || 'Anifin 元数据') + (info.ep ? ' ' + info.ep : '')).slice(0, 180)
      const description = '### 错误介绍\n' + text + '\n\n### 自动生成的上下文\n' +
        '- 作品：' + (work?.title || '') + '\n' +
        '- 年份：' + (work?.year || '') + '\n' +
        '- 类型：' + info.label + (info.ep ? ' ' + info.ep : '') + '\n' +
        '- 路径：' + (work?.path || '-')
      const d = await request('draft-issue', { title, description, work_id: work?.id || '',
        target: (work && (work as Any).contributionTarget) || {} })
      if (!d.ok) { setMessage(err(d)); return }
      const r = await request('submit', { draft_id: d.draft_id, confirm: true })
      if (r.ok) setDone(r.url); else setMessage(err(r))
    } finally { setBusy(false) }
  }
  return <div className="fixed inset-0 z-[1000] flex items-center justify-center bg-black/45 p-3" onMouseDown={e => { if (e.target === e.currentTarget && !busy) onClose() }}>
    <div role="dialog" aria-modal="true" aria-label="纠错报告" className="max-h-[92vh] w-full max-w-lg overflow-y-auto rounded-2xl border border-[color:var(--hairline)] bg-[var(--surface)] p-5 text-[#1d1d1f] shadow-[0_18px_48px_rgba(0,0,0,.28)] dark:text-[#e8ecf5]">
      <div className="mb-3 flex items-center justify-between"><h2 className="text-lg font-semibold">报告错误</h2>
        <button className={btn} disabled={busy} onClick={onClose}>关闭</button></div>
      <p className="mb-3 text-xs leading-5 opacity-75">只需填写错误介绍，其他信息（作品、季度、路径、分集等）会自动生成并提交为 GitHub Issue。</p>
      {work && <div className="mb-3 rounded-xl border border-current/15 px-3 py-2 text-xs opacity-80">
        作品：{work.title || '-'}{info.ep ? ' · ' + info.ep : ''} · {info.label}{work.path ? ' · ' + work.path : ''}
      </div>}
      {done ? <p>已提交错误报告。<a className="underline" href={done} target="_blank" rel="noreferrer">查看 Issue</a></p> : <>
        {connected === false && <div className="mb-3 rounded-xl border border-amber-400/40 bg-amber-500/10 p-3 text-sm">
          <p>请先连接 GitHub 账号，才能提交错误报告。</p>
          <button className={btn + ' mt-2'} onClick={onConnect || onClose}>前往 GitHub 连接设置</button>
        </div>}
        <label className="mb-3 block text-sm">错误介绍
          <textarea className={input} rows={5} value={intro} onChange={e => setIntro(e.target.value)} placeholder="描述你看到的错误，例如海报不对、标题错误、简介缺失或分集信息有误…" />
        </label>
        {message && <p role="alert" className="mb-2 text-sm">{message}</p>}
        <button className={btn + ' font-medium'} disabled={busy || connected !== true || !intro.trim()} onClick={submit}>{busy ? '正在提交…' : '提交错误报告'}</button>
      </>}
    </div>
  </div>
}

export function ContributionDialog({ work, onClose, onConnect }: { work?: Any, onClose: () => void, onConnect?: () => void }) {
  const [connected, setConnected] = useState<boolean | null>(null)
  const [selected, setSelected] = useState<Any>(work || null)
  const [works, setWorks] = useState<Any[]>([])
  const [query, setQuery] = useState('')
  const [draft, setDraft] = useState<Any>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState('')
  const ran = useRef<string>('')
  useEffect(() => { request('status').then(r => setConnected(!!r.connected)) }, [])
  useEffect(() => {
    if (work) return
    fetch('/api/library', { cache: 'no-store' }).then(r => r.json()).then(d => { if (d && d.ok) setWorks(d.works || []) }).catch(() => {})
  }, [work])
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy) onClose() }
    window.addEventListener('keydown', key); return () => window.removeEventListener('keydown', key)
  }, [busy, onClose])
  const runAuto = async (w: Any) => {
    if (!w || connected !== true) return
    const id = String(w.id || '')
    if (!id || ran.current === id) return
    ran.current = id
    setBusy(true); setMessage(''); setDraft(null); setDone('')
    try {
      const r = await request('auto-pr', { work_id: id })
      if (r.ok) setDraft(r); else setMessage(err(r))
    } finally { setBusy(false) }
  }
  useEffect(() => {
    if (selected && connected === true) runAuto(selected)
  }, [selected, connected])
  const pick = (w: Any) => { ran.current = ''; setSelected(w); setDraft(null); setMessage('') }
  const submit = async () => {
    if (!draft) return
    setBusy(true); setMessage('')
    try {
      const r = await request('submit', { draft_id: draft.draft_id, confirm: true })
      if (r.ok) setDone(r.url); else setMessage(err(r))
    } finally { setBusy(false) }
  }
  const filtered = works.filter((w: Any) => !query.trim() || String((w.title || '') + ' ' + (w.year || '') + ' ' + (w.path || '')).toLowerCase().includes(query.trim().toLowerCase())).slice(0, 60)
  return <div className="fixed inset-0 z-[1000] flex items-center justify-center bg-black/45 p-3" onMouseDown={e => { if (e.target === e.currentTarget && !busy) onClose() }}>
    <div role="dialog" aria-modal="true" aria-label="贡献元数据" className="max-h-[92vh] w-full max-w-lg overflow-y-auto rounded-2xl border border-[color:var(--hairline)] bg-[var(--surface)] p-5 text-[#1d1d1f] shadow-[0_18px_48px_rgba(0,0,0,.28)] dark:text-[#e8ecf5]">
      <div className="mb-3 flex items-center justify-between"><h2 className="text-lg font-semibold">贡献元数据</h2>
        <button className={btn} disabled={busy} onClick={onClose}>关闭</button></div>
      <p className="mb-3 text-xs leading-5 opacity-75">自动比对本地元数据与官方仓库，生成 PR 并提交；无需填写任何内容。</p>
      {done ? <p>已提交 PR。<a className="underline" href={done} target="_blank" rel="noreferrer">查看贡献</a></p> : <>
        {connected === false && <div className="mb-3 rounded-xl border border-amber-400/40 bg-amber-500/10 p-3 text-sm">
          <p>请先连接 GitHub 账号，才能提交元数据 PR。</p>
          <button className={btn + ' mt-2'} onClick={onConnect || onClose}>前往 GitHub 连接设置</button>
        </div>}
        {!work && !selected && (
          <div className="mb-3">
            <input aria-label="搜索作品" className={input + ' mb-2'} value={query} onChange={e => setQuery(e.target.value)} placeholder="搜索要贡献的作品" />
            <div className="max-h-52 overflow-y-auto rounded-xl border border-current/15">
              {filtered.length === 0 && <div className="p-3 text-xs opacity-60">没有匹配的作品</div>}
              {filtered.map((w: Any) => <button key={w.id} className="block w-full border-b border-current/10 px-3 py-2 text-left text-sm last:border-b-0 hover:bg-current/5" onClick={() => pick(w)}>
                <span className="font-medium">{w.title}</span>{w.year ? <span className="ml-1 text-xs opacity-60">{w.year}</span> : null}
              </button>)}
            </div>
          </div>
        )}
        {selected && <div className="mb-3 rounded-xl border border-current/15 px-3 py-2 text-xs opacity-80">
          作品：{selected.title || '-'}{selected.year ? ' (' + selected.year + ')' : ''}{selected.path ? ' · ' + selected.path : ''}
        </div>}
        {busy && <p className="mb-2 text-sm opacity-75">正在比对本地元数据与仓库…</p>}
        {message && <p role="alert" className="mb-2 text-sm">{message}</p>}
        {draft && <div className="mb-3 rounded-xl border border-current/15 p-3 text-sm">
          <p className="font-medium">{draft.title}</p>
          {Array.isArray(draft.files) && draft.files.length > 0 && <ul className="mt-1 list-disc pl-5 text-xs opacity-80">{draft.files.map((f: string) => <li key={f}>{f}</li>)}</ul>}
          {draft.diff && <details className="mt-2"><summary className="cursor-pointer text-xs">查看自动生成的修改内容</summary><pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all text-xs">{draft.diff}</pre></details>}
        </div>}
        {draft && <button className={btn + ' font-medium'} disabled={busy} onClick={submit}>{busy ? '正在提交…' : '确认提交 PR'}</button>}
      </>}
    </div>
  </div>
}
