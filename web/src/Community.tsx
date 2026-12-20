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
    {s.connected ? <>
      <p className="text-sm">已连接：{s.login}</p>
      <label className="my-2 flex items-center gap-2 text-sm"><input type="checkbox" checked={!!s.mcp_enabled}
        onChange={e => act('bind-mcp', { enabled: e.target.checked })} />允许小龙猫使用此账号提交社区贡献</label>
      <button className={btn} onClick={() => act('disconnect', {})}>断开 GitHub</button>
    </> : !flow ? <button className={btn} onClick={async () => {
      const r = await request('start', {}); if (r.ok) { setFlow(r); setMessage('') } else setMessage(err(r))
    }}>连接 GitHub</button> : <div className="space-y-2 text-sm">
      <p>在 GitHub 授权页面输入验证码</p><strong className="text-xl tracking-widest">{flow.user_code}</strong>
      <div className="flex flex-wrap gap-2">
        <a href={flow.verification_uri} target="_blank" rel="noopener noreferrer" className={btn}>用浏览器打开 GitHub</a>
        <button className={btn} onClick={async () => setMessage(await copyText(flow.verification_uri) ? '授权链接已复制' : '复制失败，请手动选择链接')}>复制授权链接</button>
        <button className={btn} onClick={async () => setMessage(await copyText(flow.user_code) ? '验证码已复制' : '请手动选择验证码')}>复制验证码</button>
      </div>
      <input aria-label="GitHub 授权链接" readOnly className={input} value={flow.verification_uri} onFocus={e => e.currentTarget.select()} />
      <p className="opacity-70">若客户端未打开系统浏览器，请复制链接后在浏览器中打开。</p>
      <button className={btn} onClick={() => setFlow(null)}>取消</button>
    </div>}
    <div className="mt-3"><button className={btn} onClick={() => setNewDialog(true)}>新增元数据贡献</button></div>
    {newDialog && <ContributionDialog onClose={() => setNewDialog(false)} onConnect={() => {
      setNewDialog(false); setTimeout(() => document.getElementById('set-community')?.scrollIntoView({ behavior: 'smooth' }), 50)
    }} />}
    {starDialog && <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black/45 p-4"
      onKeyDown={e => { if (e.key === 'Escape' && !starring) dismissStar() }}>
      <div role="dialog" aria-modal="true" aria-labelledby="star-title"
        className="w-full max-w-sm rounded-2xl bg-[var(--surface)] p-5 shadow-xl" style={{ backgroundColor: 'var(--bg, #242424)', color: 'var(--text, #fff)' }}>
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

const xml = (s: string) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
function template(title: string, movie: boolean) {
  const tag = movie ? 'movie' : 'tvshow'
  return '<?xml version="1.0" encoding="utf-8"?>\n<' + tag + '>\n  <title>' + xml(title) +
    '</title>\n  <plot></plot>\n</' + tag + '>\n'
}
type FileItem = { path: string, sha: string | null, content: string, encoding?: string }
type Evidence = { name: string, content: string }

function nfoDocument(content: string): XMLDocument | null {
  const doc = new DOMParser().parseFromString(content, 'application/xml')
  return doc.querySelector('parsererror') ? null : doc
}
function nfoValue(content: string, field: string): string {
  const root = nfoDocument(content)?.documentElement
  return Array.from(root?.children || []).find(e => e.tagName === field)?.textContent || ''
}
function editNfo(content: string, field: string, value: string): string {
  const doc = nfoDocument(content)
  if (!doc) return content
  const root = doc.documentElement
  let el = Array.from(root.children).find(e => e.tagName === field)
  if (!el) { el = doc.createElement(field); root.appendChild(el) }
  el.textContent = value
  return new XMLSerializer().serializeToString(doc)
}
function actorValues(content: string): { name: string, role: string }[] {
  const root = nfoDocument(content)?.documentElement
  return Array.from(root?.children || []).filter(e => e.tagName === 'actor').map(e => ({
    name: e.querySelector('name')?.textContent || '', role: e.querySelector('role')?.textContent || '',
  }))
}
function editActor(content: string, index: number, field: string, value: string, remove = false): string {
  const doc = nfoDocument(content)
  if (!doc) return content
  const root = doc.documentElement
  const actors = Array.from(root.children).filter(e => e.tagName === 'actor')
  if (remove) actors[index]?.remove()
  else {
    let actor = actors[index]
    if (!actor) { actor = doc.createElement('actor'); root.appendChild(actor) }
    let el = actor.querySelector(field)
    if (!el) { el = doc.createElement(field); actor.appendChild(el) }
    el.textContent = value
  }
  return new XMLSerializer().serializeToString(doc)
}

export function ContributionDialog({ work, onClose, onConnect }: { work?: Data, onClose: () => void, onConnect?: () => void }) {
  const initialPath = work?.path ? work.path + '/' + (work.library === '电影' ? 'movie.nfo' : 'tvshow.nfo') : ''
  const [mode, setMode] = useState<'pr' | 'issue'>('pr')
  const [asDraft, setAsDraft] = useState(false)
  const [category, setCategory] = useState('动漫')
  const [group, setGroup] = useState('')
  const [workFolder, setWorkFolder] = useState('')
  const [newTitle, setNewTitle] = useState('')
  const [connected, setConnected] = useState<boolean | null>(null)
  useEffect(() => { request('status').then(r => setConnected(!!r.connected)) }, [])
  const [path, setPath] = useState(initialPath)
  const [files, setFiles] = useState<FileItem[]>([])
  const [available, setAvailable] = useState<string[]>([])
  const [listing, setListing] = useState(false)
  const [index, setIndex] = useState(0)
  const [title, setTitle] = useState(work ? '修正 ' + work.title : '')
  const [description, setDescription] = useState('')
  const initialTarget = work?.title ? work.title + (work.contributionTarget?.kind === 'episode'
    ? ' S' + work.contributionTarget.season + ' E' + work.contributionTarget.episode : '') : ''
  const [categoryType, setCategoryType] = useState(work?.contributionTarget?.kind || 'other')
  const [targetName, setTargetName] = useState(initialTarget)
  const [actual, setActual] = useState('')
  const [expected, setExpected] = useState('')
  const [sources, setSources] = useState('')
  const [evidence, setEvidence] = useState<Evidence[]>([])
  const [draft, setDraft] = useState<Data>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState('')
  const load = async (p: string) => {
    if (!p.trim()) { setMessage('请输入完整元数据文件路径'); return }
    const existing = files.findIndex(f => f.path === p.trim())
    if (existing >= 0) { setIndex(existing); return }
    setBusy(true); setMessage('')
    try {
      const r = await request('read', { path: p.trim() })
      if (!r.ok) { setMessage(err(r)); return }
      let content = r.content || ''
      if (work?.id && p.startsWith(work.path + '/')) {
        const local = await request('local', { work_id: work.id, path: p.trim() })
        if (local.ok) content = local.content
      }
      if (!content && p.endsWith('.nfo')) content = template(work?.title || newTitle || '', p.endsWith('/movie.nfo'))
      const image = /\.(jpg|jpeg|png|webp)$/i.test(p.trim())
      setFiles(old => [...old, { path: p.trim(), sha: r.sha, content, encoding: image ? 'base64' : 'utf-8' }]); setIndex(files.length)
      setPath(''); setDraft(null)
    } finally { setBusy(false) }
  }
  const update = (content: string) => {
    setFiles(old => old.map((f, i) => i === index ? { ...f, content } : f)); setDraft(null)
  }
  const target = work?.contributionTarget || {}
  const episodeCode = target.kind === 'episode'
    ? 'S' + String(target.season).padStart(2, '0') + 'E' + String(target.episode).padStart(2, '0') : ''
  const related = episodeCode ? available.filter(p => p.toUpperCase().includes(episodeCode)) : []
  useEffect(() => {
    if (!work?.path || connected !== true) return
    let live = true
    setListing(true)
    request('files', { path: work.path, work_id: work.id }).then(r => {
      if (!live) return
      setListing(false)
      if (!r.ok) { setMessage(err(r)); return }
      const paths: string[] = r.files || []
      setAvailable(paths)
      const target = work.contributionTarget || {}
      let selected = ''
      if (target.kind === 'poster') selected = paths.find(p => /\/(poster|folder)\.(jpg|jpeg|png|webp)$/i.test(p)) || ''
      if (target.kind === 'work') selected = paths.find(p => /\/(tvshow|movie)\.nfo$/i.test(p)) || ''
      if (target.kind === 'source') selected = paths.find(p => /\.sources\.json$/i.test(p)) || ''
      if (target.kind === 'episode') {
        const code = 'S' + String(target.season).padStart(2, '0') + 'E' + String(target.episode).padStart(2, '0')
        const matches = paths.filter(p => p.toUpperCase().includes(code))
        selected = matches.find(p => /\.nfo$/i.test(p)) || matches[0] || ''
      }
      if (selected) load(selected)
    })
    return () => { live = false }
  }, [work?.path, work?.id, connected])
  const preview = async () => {
    setBusy(true); setMessage('')
    const report = { category: categoryType, target: targetName, actual, expected,
      sources: sources.split(/\s+/).filter(Boolean), evidence }
    const r = await request(mode === 'pr' ? 'draft-pr' : 'draft-issue', { title, description, files, report, as_draft: asDraft })
    setBusy(false)
    if (r.ok) setDraft(r); else setMessage(err(r))
  }
  const submit = async () => {
    setBusy(true); setMessage('')
    const r = await request('submit', { draft_id: draft.draft_id, confirm: true })
    setBusy(false)
    if (r.ok) setDone(r.url); else setMessage(err(r))
  }
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy) onClose() }
    window.addEventListener('keydown', key); return () => window.removeEventListener('keydown', key)
  }, [busy, onClose])
  return <div className="fixed inset-0 z-[1000] flex items-center justify-center bg-black/55 p-3" onMouseDown={e => { if (e.target === e.currentTarget && !busy) onClose() }}>
    <div role="dialog" aria-modal="true" aria-label="元数据社区贡献" className="max-h-[92vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-[var(--surface,#202126)] p-5 text-[color:var(--text,#eee)] shadow-xl">
      <div className="mb-3 flex items-center justify-between"><h2 className="text-lg font-semibold">元数据社区贡献</h2>
        <button className={btn} disabled={busy} onClick={onClose}>关闭</button></div>
      {done ? <p>已提交到 GitHub。<a className="underline" href={done} target="_blank" rel="noreferrer">查看贡献</a></p> : <>
        <div className="mb-3 flex gap-2">
          <button className={btn} onClick={() => { setMode('issue'); setDraft(null) }}>报告错误</button>
          <button className={btn} onClick={() => { setMode('pr'); setDraft(null) }}>提交 PR</button>
        </div>
        {connected === false && <div role="status" className="mb-3 text-sm">
          <p>请先连接 GitHub 账号，才能公开报告或提交 PR。</p>
          <button className={btn + ' mt-2'} onClick={onConnect || onClose}>前往 GitHub 连接设置</button>
        </div>}
        <p className="mb-3 text-xs opacity-75">{mode === 'issue' ? '报告会公开为 GitHub Issue。' : '编辑或添加 NFO、分集 sources.json 和图片，提交后由维护者审核。请勿包含账号、直链凭证等私人信息。'}</p>
        <label className="mb-2 block text-sm">标题<input className={input} value={title} onChange={e => { setTitle(e.target.value); setDraft(null) }} /></label>
        <label className="mb-3 block text-sm">说明<textarea className={input} rows={3} value={description} onChange={e => { setDescription(e.target.value); setDraft(null) }} placeholder="说明错误或修改依据与公开来源" /></label>
        <fieldset className="mb-3 grid gap-2 rounded-xl border border-current/20 p-3">
          <legend className="px-1 text-sm font-semibold">详细纠错信息</legend>
          <label className="text-sm">问题类型
            <select className={input} value={categoryType} onChange={e => { setCategoryType(e.target.value); setDraft(null) }}>
              <option value="poster">海报或图片</option><option value="work">作品资料或简介</option>
              <option value="episode">单集内容</option><option value="source">视频来源</option><option value="other">其他或新增</option>
            </select>
          </label>
          <label className="text-sm">受影响的作品、单集或资源<input className={input} value={targetName}
            onChange={e => { setTargetName(e.target.value); setDraft(null) }} placeholder="作品名、季度、第几集或文件路径" /></label>
          <label className="text-sm">当前错误<textarea className={input} rows={2} value={actual}
            onChange={e => { setActual(e.target.value); setDraft(null) }} placeholder="描述当前显示的内容及错误" /></label>
          <label className="text-sm">建议修正<textarea className={input} rows={2} value={expected}
            onChange={e => { setExpected(e.target.value); setDraft(null) }} placeholder="正确内容及判断依据" /></label>
          <label className="text-sm">公开参考链接<textarea className={input} rows={2} value={sources}
            onChange={e => { setSources(e.target.value); setDraft(null) }} placeholder="每行一个 HTTPS 官方资料链接" /></label>
          <label className="text-sm">附加错误截图或证据图片
            <input type="file" multiple accept="image/png,image/jpeg,image/webp" className="block" onChange={async e => {
              const selected = Array.from(e.target.files || []); e.target.value = ''
              if (selected.length + evidence.length > 3 || selected.some(f => f.size > 2 * 1024 * 1024 || !/\.(png|jpe?g|webp)$/i.test(f.name))) {
                setMessage('最多 3 张 PNG、JPEG 或 WebP 图片，每张不超过 2 MB'); return
              }
              const added = await Promise.all(selected.map(f => new Promise<Evidence>((resolve, reject) => {
                const reader = new FileReader()
                reader.onload = () => resolve({ name: f.name, content: String(reader.result).split(',')[1] || '' })
                reader.onerror = reject; reader.readAsDataURL(f)
              }))).catch(() => { setMessage('读取图片失败'); return [] as Evidence[] })
              setEvidence(old => [...old, ...added].slice(0, 3)); setDraft(null)
            }} />
          </label>
          <p className="text-xs opacity-70">至少提供参考链接或截图。提交时图片将公开上传到你的 GitHub 派生仓库，请移除账号、直链凭证等隐私。</p>
          {evidence.map((f, i) => <div key={i} className="flex items-center gap-2 text-xs">
            <img alt={f.name} src={'data:image/' + (/\.png$/i.test(f.name) ? 'png' : /\.webp$/i.test(f.name) ? 'webp' : 'jpeg') + ';base64,' + f.content}
              className="h-14 w-20 rounded object-contain" />
            <span className="min-w-0 flex-1 truncate">{f.name}</span>
            <button className={btn} onClick={() => { setEvidence(old => old.filter((_, n) => n !== i)); setDraft(null) }}>移除</button>
          </div>)}
        </fieldset>
        {mode === 'pr' && <>
          <label className="mb-2 flex items-center gap-2 text-sm"><input type="checkbox" checked={asDraft}
            onChange={e => { setAsDraft(e.target.checked); setDraft(null) }} />以草稿 PR 提交</label>
          {work && <div className="mb-3">
            {related.length > 0 && <div className="mb-2 flex flex-wrap gap-2">
              {related.map(p => <button key={p} className={btn} disabled={busy} onClick={() => load(p)}>
                {/\.nfo$/i.test(p) ? '纠正单集内容' : /\.json$/i.test(p) ? '纠正视频来源' : '纠正单集图片'}
              </button>)}
            </div>}
            <label className="block text-sm">选择作品中的文件
              <select className={input} value="" disabled={busy || listing} onChange={e => { if (e.target.value) load(e.target.value) }}>
                <option value="">{listing ? '正在查询文件…' : '选择海报、作品资料或单集文件'}</option>
                <optgroup label="作品资料与图片">{available.filter(p => p.split('/').length === 4).map(p => <option key={p} value={p}>{p.split('/').pop()}</option>)}</optgroup>
                <optgroup label="单集资料与图片">{available.filter(p => p.split('/').length === 5).map(p => <option key={p} value={p}>{p.split('/').slice(3).join(' / ')}</option>)}</optgroup>
              </select>
            </label>
          </div>}
          {!work && !files.length && <details className="mb-3 text-sm" open>
            <summary className="cursor-pointer">创建新作品</summary>
            <div className="mt-2 grid gap-2">
              <select className={input} value={category} onChange={e => setCategory(e.target.value)}>
                {['动漫', '电视剧', '电影'].map(x => <option key={x}>{x}</option>)}
              </select>
              <input className={input} value={group} onChange={e => setGroup(e.target.value)} placeholder="季度或年份，例如 2026年-秋季番" />
              <input className={input} value={workFolder} onChange={e => setWorkFolder(e.target.value)} placeholder="作品目录，例如 作品名 (2026)" />
              <input className={input} value={newTitle} onChange={e => setNewTitle(e.target.value)} placeholder="作品标题" />
              <button className={btn} disabled={busy || !group.trim() || !workFolder.trim() || !newTitle.trim()} onClick={() => {
                const parts = [category, group.trim(), workFolder.trim(), category === '电影' ? 'movie.nfo' : 'tvshow.nfo']
                if (parts.some(x => x.includes('/') || x.includes('\\') || x === '.' || x === '..')) { setMessage('目录名不能包含路径分隔符'); return }
                if (!title) setTitle('新增 ' + newTitle)
                load(parts.join('/'))
              }}>创建 NFO 草稿</button>
            </div>
          </details>}
          <label className="block text-sm">仓库文件路径</label>
          <div className="mb-2 flex gap-2"><input className={input} value={path} onChange={e => setPath(e.target.value)} placeholder="动漫/2026年-秋季番/作品 (2026)/tvshow.nfo" />
            <button className={btn} disabled={busy} onClick={() => load(path)}>读取</button></div>
          {!files.length && initialPath && <button className={btn} disabled={busy} onClick={() => load(initialPath)}>读取当前作品</button>}
          {files.length > 0 && <>
            <select className={input} value={index} onChange={e => setIndex(Number(e.target.value))}>
              {files.map((f, i) => <option key={f.path} value={i}>{f.path}</option>)}
            </select>
            {files[index]?.path.toLowerCase().endsWith('.nfo') && nfoDocument(files[index].content) && <div className="mt-2 grid gap-2">
              <label className="text-sm">作品或分集标题<input className={input} value={nfoValue(files[index].content, 'title')}
                onChange={e => update(editNfo(files[index].content, 'title', e.target.value))} /></label>
              <label className="text-sm">简介<textarea className={input} rows={3} value={nfoValue(files[index].content, 'plot')}
                onChange={e => update(editNfo(files[index].content, 'plot', e.target.value))} /></label>
              <label className="text-sm">评分<input className={input} value={nfoValue(files[index].content, 'rating')}
                onChange={e => update(editNfo(files[index].content, 'rating', e.target.value))} /></label>
              <label className="text-sm">播出日期<input className={input} value={nfoValue(files[index].content, 'aired')}
                onChange={e => update(editNfo(files[index].content, 'aired', e.target.value))} placeholder="YYYY-MM-DD" /></label>
              {/^(tvshow|movie)$/.test(nfoDocument(files[index].content)?.documentElement.tagName || '') && <>
                <label className="text-sm">原始标题<input className={input} value={nfoValue(files[index].content, 'originaltitle')}
                  onChange={e => update(editNfo(files[index].content, 'originaltitle', e.target.value))} /></label>
                <div className="grid gap-2 text-sm">
                  <span>演员与配音</span>
                  {actorValues(files[index].content).map((a, i) => <div key={i} className="flex gap-2">
                    <input aria-label="演员姓名" className={input} value={a.name} onChange={e => update(editActor(files[index].content, i, 'name', e.target.value))} />
                    <input aria-label="角色" className={input} value={a.role} onChange={e => update(editActor(files[index].content, i, 'role', e.target.value))} />
                    <button className={btn} onClick={() => update(editActor(files[index].content, i, '', '', true))}>移除</button>
                  </div>)}
                  <button className={btn} onClick={() => update(editActor(files[index].content, actorValues(files[index].content).length, 'name', ''))}>添加演员</button>
                </div>
              </>}
            </div>}
            {files[index]?.encoding === 'base64' ? <label className="block py-2 text-sm">
              {files[index].content && <img className="mb-2 max-h-48 rounded-lg object-contain" alt="当前图片预览"
                src={'data:image/' + (/\.png$/i.test(files[index].path) ? 'png' : /\.webp$/i.test(files[index].path) ? 'webp' : 'jpeg') + ';base64,' + files[index].content} />}
              选择替换图片
              <input type="file" accept="image/png,image/jpeg,image/webp" className="block" onChange={e => {
                const f = e.target.files?.[0]
                if (!f) return
                if (f.size > 2 * 1024 * 1024) { setMessage('图片不能超过 2 MB'); return }
                const reader = new FileReader()
                reader.onload = () => update(String(reader.result).split(',')[1] || '')
                reader.readAsDataURL(f)
              }} /></label> :
              <textarea aria-label="文件内容" className={input + ' mt-2 font-mono'} rows={10} value={files[index]?.content || ''} onChange={e => update(e.target.value)} />}
            <button className={btn} onClick={() => { setFiles(old => old.filter((_, i) => i !== index)); setIndex(0); setDraft(null) }}>移除此文件</button>
          </>}
          <p className="mt-2 text-xs opacity-70">新增文件请先填写路径并读取；不存在的文件会创建空草稿。图片可通过小龙猫工具以 base64 添加。</p>
        </>}
        {draft && <div className="my-3 rounded-xl border border-current/20 p-3 text-sm">
          <strong>提交预览</strong><p>{draft.title}</p>
          {draft.files ? <ul className="list-disc pl-5">{draft.files.map((f: string) => <li key={f}>{f}</li>)}</ul> : <p className="whitespace-pre-wrap">{draft.description}</p>}
          {draft.diff && <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all text-xs">{draft.diff}</pre>}
          {draft.body && <details className="mt-2"><summary className="cursor-pointer">查看完整报告与机器审核信息</summary>
            <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all text-xs">{draft.body}</pre>
          </details>}
          <p className="mt-1 opacity-75">确认后将公开提交到 GitHub。</p>
        </div>}
        {message && <p role="alert" className="my-2 text-sm">{message}</p>}
        {draft ? <button className={btn} disabled={busy} onClick={submit}>确认提交到 GitHub</button> :
          <button className={btn + ' mt-3'} disabled={busy || connected !== true || !title.trim() || !description.trim() ||
            !targetName.trim() || !actual.trim() || !expected.trim() || (!sources.trim() && !evidence.length) ||
            (mode === 'pr' && !files.length)} onClick={preview}>生成预览</button>}
      </>}
    </div>
  </div>
}
