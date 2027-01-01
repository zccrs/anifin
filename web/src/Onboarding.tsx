import { useEffect, useRef, useState } from 'react'

const STORAGE_KEY = 'anifin_onboarding_v2'

type Step = {
  title: string
  description: string
  flow: string[]
  detail: string
  mirrorProbe?: boolean
  settingsJump?: boolean
}

type ProbeResult = { id: string; label: string; ok: boolean; ms: number; error?: string }
type ProbeResponse = { ok?: boolean; error?: string; results?: unknown; recommended?: unknown }
type ConfigResponse = { ok?: boolean; error?: string; config?: unknown }

function isProbeResult(value: unknown): value is ProbeResult {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const item = value as Record<string, unknown>
  return typeof item.id === 'string' && typeof item.label === 'string' &&
    typeof item.ok === 'boolean' && typeof item.ms === 'number'
}

async function postJson(path: string, body: Record<string, unknown> = {}): Promise<unknown> {
  try {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    return await res.json()
  } catch (e) {
    return { ok: false, error: String(e) }
  }
}

export function hasSeenOnboarding() {
  try { return localStorage.getItem(STORAGE_KEY) === 'done' } catch { return false }
}

const steps: Step[] = [
  {
    title: '认识 Anifin',
    description: '在首页按季度找作品，追番后，新集会自动加入你的媒体库。',
    flow: ['内建目录', '季度元数据', '我的媒体库'],
    detail: '季度目录默认链接内建资料。开始追番时，海报、简介和分集资料会完整复制到用户库，之后更新季度不会改动这份副本。',
  },
  {
    title: '准备存储',
    description: '在「设置 → 存储与下载」选择视频目录。使用 115 离线下载时，请先登录 115。',
    flow: ['打开存储', '浏览挂载', '选择目录'],
    detail: '「存储」里固定显示「懒猫网盘」。还可以通过挂载向导添加 115 和夸克账号。',
  },
  {
    title: '连接懒猫下载器',
    description: '下载到本地或网盘挂载目录时，先安装并启动懒猫下载器，再选择本地目录。',
    flow: ['安装下载器', '选视频目录', '检查并保存'],
    detail: '在存储与下载中选择虚拟视频存储目录。选择懒猫网盘时需要懒猫下载器，也可配置 115 离线加速。',
  },
  {
    title: '探测 git 加速源',
    description: '元数据都通过 git 拉取，选一个能连上的加速源很重要。',
    flow: ['探测加速源', '查看延迟', '应用选择'],
    detail: '点击探测会并行测试 GitHub 与常用镜像的 git 连通性和延迟，推荐最快的可用项；应用后仅更新元数据同步的 GitHub 加速通道，不会修改元数据或自定义地址。',
    mirrorProbe: true,
  },
  {
    title: '管理季度元数据',
    description: '在设置中查看季度元数据状态并刷新资料，按最低评分、儿童内容和 R18 过滤作品。',
    flow: ['查看季度', '刷新资料', '查看进度'],
    detail: '在设置页查看季度元数据状态并手动刷新，在下载页查看元数据任务进度。',
  },
  {
    title: '开始追番',
    description: '打开作品详情，选择发布渠道和需要补齐的历史季度。追番页也可以立即检查更新。',
    flow: ['选作品', '追番', '自动入库'],
    detail: '在 Jellyfin 中收藏元数据作品也会触发追番。用户库扫描到对应作品后，收藏会转移过去。',
  },
  {
    title: '用播放器观看',
    description: '在设置里建好媒体用户，把服务地址和账号填进 Jellyfin 播放器就能看。',
    flow: ['打开设置', '新建媒体用户', '复制服务地址', '播放器登录'],
    detail: '① 打开「设置 → 内置媒体服务」；② 新建媒体用户，点「复制用户名」「复制密码」记下账号；③ 点「复制服务地址」；④ 在 Jellyfin 播放器客户端（如 SenPlayer、Infuse 或 Jellyfin 官方 App）添加服务器，填入服务地址、用户名和密码登录。同一个账号也用于弹幕和直连播放。',
    settingsJump: true,
  },
  {
    title: '连接小龙猫',
    description: '在设置中向右滑动「连接小龙猫」，把连接说明复制到小龙猫的对话里发送。',
    flow: ['复制说明', '发送给小龙猫', '确认已连接'],
    detail: '连接后可开启自动选源和下载后检查。若再登录 GitHub 账号并开启授权，小龙猫还能作为你和项目之间的客服桥梁：把报错、建议或数据修正需求发给它，由它代为提交 Issue、数据纠错或 PR。连接说明包含私密凭据，请勿分享；需要撤销访问时在设置中断开连接。',
  },
  {
    title: '接收更新通知',
    description: '右上角的铃铛会显示下载完成和追番冲突等消息。点开后可将通知标记为已读。',
    flow: ['添加渠道', '发送测试', '确认收到'],
    detail: '要在手机上接收提醒，可以在设置中添加 Bark、Webhook 或 Telegram，并发送测试消息。也可以先浏览首页，之后从帮助重新打开指南。',
  },
]

export function Onboarding({ open, onClose, onNavigate, onConfigSaved }: {
  open: boolean
  onClose: () => void
  onNavigate: (page: 'settings' | 'home') => void
  onConfigSaved?: (config: Record<string, unknown>) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const [step, setStep] = useState(0)
  const [mirrorBusy, setMirrorBusy] = useState(false)
  const [mirrorApplying, setMirrorApplying] = useState(false)
  const [mirrorResults, setMirrorResults] = useState<ProbeResult[]>([])
  const [mirrorRecommended, setMirrorRecommended] = useState('')
  const [mirrorSelected, setMirrorSelected] = useState('')
  const [mirrorError, setMirrorError] = useState('')
  const [mirrorMsg, setMirrorMsg] = useState('')

  useEffect(() => {
    const el = dialog.current
    if (!el) return
    if (open && !el.open) {
      setStep(0)
      setMirrorResults([])
      setMirrorRecommended('')
      setMirrorSelected('')
      setMirrorError('')
      setMirrorMsg('')
      el.showModal()
    }
    if (!open && el.open) el.close()
  }, [open])
  useEffect(() => { if (open) heading.current?.focus() }, [open, step])

  function finish() {
    try { localStorage.setItem(STORAGE_KEY, 'done') } catch { /* storage may be unavailable */ }
    onClose()
  }
  function navigate(page: 'settings' | 'home') { finish(); onNavigate(page) }

  async function probeMirrors() {
    if (mirrorBusy) return
    setMirrorBusy(true)
    setMirrorError('')
    setMirrorMsg('')
    setMirrorResults([])
    setMirrorRecommended('')
    setMirrorSelected('')
    try {
      const data = await postJson('/api/meta/sync/probe')
      if (!data || typeof data !== 'object' || Array.isArray(data)) {
        setMirrorError('探测失败')
        return
      }
      const resp = data as ProbeResponse
      if (resp.ok === false) {
        setMirrorError(typeof resp.error === 'string' ? resp.error : '探测失败')
        return
      }
      const results = (Array.isArray(resp.results) ? resp.results : []).filter(isProbeResult)
      setMirrorResults(results)
      const preferred = typeof resp.recommended === 'string' ? resp.recommended : ''
      if (preferred && results.some((r) => r.id === preferred && r.ok)) {
        setMirrorRecommended(preferred)
        setMirrorSelected(preferred)
      } else {
        setMirrorMsg(results.some((r) => r.ok) ? '请选择可用的加速源' : '没有探测到可用的加速源')
      }
    } finally {
      setMirrorBusy(false)
    }
  }

  async function applyMirror() {
    if (!mirrorSelected || mirrorSelected === 'custom' || mirrorApplying) return
    const chosen = mirrorResults.find((r) => r.id === mirrorSelected && r.ok)
    if (!chosen) return
    setMirrorApplying(true)
    setMirrorError('')
    setMirrorMsg('')
    try {
      const data = await postJson('/api/config', { meta_sync: { mirror: chosen.id } })
      if (!data || typeof data !== 'object' || Array.isArray(data)) {
        setMirrorError('保存失败')
        return
      }
      const resp = data as ConfigResponse
      if (resp.ok === false) {
        setMirrorError(typeof resp.error === 'string' ? resp.error : '保存失败')
        return
      }
      setMirrorMsg('已应用：' + chosen.label)
      if (resp.config && typeof resp.config === 'object' && !Array.isArray(resp.config)) {
        onConfigSaved?.(resp.config as Record<string, unknown>)
      }
    } finally {
      setMirrorApplying(false)
    }
  }

  const current = steps[step]
  return (
    <dialog ref={dialog} className="onboarding-dialog" aria-labelledby="onboarding-title"
      aria-describedby="onboarding-description" onCancel={(e) => { e.preventDefault(); finish() }}>
      <div className="onboarding-content">
        <div className="onboarding-top">
          <span className="onboarding-brand"><span aria-hidden="true">✦</span> Anifin 入门指南</span>
          <button type="button" className="onboarding-skip" onClick={finish}>跳过指南</button>
        </div>
        <div className="onboarding-progress" aria-label={`第 ${step + 1} 步，共 ${steps.length} 步`}>
          {steps.map((s, i) => <button key={s.title} type="button" onClick={() => setStep(i)}
            aria-label={`第 ${i + 1} 步，${s.title}`} aria-current={i === step ? 'step' : undefined}
            className={i <= step ? 'is-visited' : ''} />)}
        </div>
        <p className="onboarding-count">第 {step + 1} 步 / 共 {steps.length} 步</p>
        <h2 ref={heading} id="onboarding-title" tabIndex={-1}>{current.title}</h2>
        <p id="onboarding-description" className="onboarding-description">{current.description}</p>
        <div className="onboarding-flow" aria-label="流程示意">
          {current.flow.map((label, i) => <div className="onboarding-flow-part" key={label}>
            {i > 0 && <span className="onboarding-arrow" aria-hidden="true">→</span>}
            <span className="onboarding-node">{label}</span>
          </div>)}
        </div>
        <p className="onboarding-detail">{current.detail}</p>
        {current.settingsJump && (
          <div className="onboarding-probe">
            <p className="onboarding-detail">服务地址：<code className="break-all">{typeof window !== 'undefined' ? window.location.origin + '/jellyfin' : '/jellyfin'}</code></p>
            <div className="onboarding-probe-actions" style={{ marginTop: 10 }}>
              <button type="button" className="onboarding-primary" onClick={() => navigate('settings')}>去设置配置</button>
            </div>
          </div>
        )}
        {current.mirrorProbe && (
          <div className="onboarding-probe">
            <div className="onboarding-probe-actions">
              <button type="button" className="onboarding-secondary" onClick={probeMirrors} disabled={mirrorBusy}>
                {mirrorBusy ? '探测中…' : '探测加速源'}
              </button>
              <button type="button" className="onboarding-primary" onClick={applyMirror}
                disabled={!mirrorSelected || mirrorApplying}>
                {mirrorApplying ? '应用中…' : '应用'}
              </button>
            </div>
            {mirrorError && <div role="alert" className="onboarding-probe-error">{mirrorError}</div>}
            {mirrorResults.length > 0 && (
              <div className="onboarding-mirror-list" aria-label="加速源探测结果">
                {mirrorResults.map((r) => (
                  <label key={r.id} className={'onboarding-mirror-row' + (r.ok ? '' : ' is-bad')}>
                    <input type="radio" name="onboarding-mirror" value={r.id}
                      checked={mirrorSelected === r.id} disabled={!r.ok || mirrorApplying}
                      onChange={() => { setMirrorSelected(r.id); setMirrorMsg('') }} />
                    <span className="onboarding-mirror-label">{r.label}</span>
                    <span className="onboarding-mirror-status">
                      {r.ok ? `可用 · ${r.ms} ms` : `不可用${r.error ? '：' + r.error : ''}`}
                    </span>
                    {mirrorRecommended === r.id ? <span className="onboarding-mirror-tag">推荐</span> : null}
                  </label>
                ))}
              </div>
            )}
            {mirrorMsg && <div role="status" className="onboarding-probe-msg">{mirrorMsg}</div>}
          </div>
        )}
        <div className="onboarding-actions">
          <button type="button" className="onboarding-secondary" disabled={step === 0}
            onClick={() => setStep(step - 1)}>上一步</button>
          {step < steps.length - 1
            ? <button type="button" className="onboarding-primary" onClick={() => setStep(step + 1)}>下一步</button>
            : <button type="button" className="onboarding-primary" onClick={() => navigate('settings')}>前往设置</button>}
        </div>
        {step === steps.length - 1 && <button type="button" className="onboarding-home" onClick={() => navigate('home')}>先浏览首页</button>}
      </div>
    </dialog>
  )
}
