import { useEffect, useRef, useState } from 'react'

const STORAGE_KEY = 'anifin_onboarding_v1'

export function hasSeenOnboarding() {
  try { return localStorage.getItem(STORAGE_KEY) === 'done' } catch { return false }
}

const steps = [
  {
    title: '认识 Anifin',
    description: 'Anifin 管理元数据、追番和下载任务。Jellyfin 负责展示和播放已经生成的媒体条目。',
    flow: ['内建元数据', '可更新的 meta', '用户库 user meta'],
    detail: 'meta 默认按季度或年份链接内建数据。开始追番后，作品元数据会完整复制到用户库，后续下载生成的 .strm 也放在用户库。',
  },
  {
    title: '准备存储',
    description: '在设置的存储与下载中添加 115、夸克或 WebDAV 挂载。离线下载需要可用的 115 账号。',
    flow: ['添加挂载', '测试连接', '保存账号'],
    detail: '挂载凭据保存在应用配置中。没有配置存储时，仍可浏览元数据和设置追番，下载需要先完成存储配置。',
  },
  {
    title: '选择作品并追番',
    description: '在首页切换季度，或用搜索找到作品。进入详情后选择开始追番和下载渠道。',
    flow: ['浏览作品', '选择渠道', '检查并下载'],
    detail: '引擎定时检查新集，也可以在追番页立即检查。下载完成后会生成 .strm，并请求 Jellyfin 刷新。',
  },
  {
    title: '连接 Jellyfin 和通知',
    description: '内嵌 Jellyfin 会自动初始化媒体库。使用已有服务时，在设置中填写地址和 API Key 并测试连接。',
    flow: ['元数据库', '我的追番', '播放与通知'],
    detail: '在通过 Anifin 打开的 Jellyfin 中收藏元数据作品可触发追番。用户库条目被扫描到后，收藏会转移到用户库。通知渠道可发送测试消息。',
  },
]

export function Onboarding({ open, onClose, onNavigate }: {
  open: boolean
  onClose: () => void
  onNavigate: (page: 'settings' | 'home') => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const [step, setStep] = useState(0)

  useEffect(() => {
    const el = dialog.current
    if (!el) return
    if (open && !el.open) { setStep(0); el.showModal() }
    if (!open && el.open) el.close()
  }, [open])
  useEffect(() => { if (open) heading.current?.focus() }, [open, step])

  function finish() {
    try { localStorage.setItem(STORAGE_KEY, 'done') } catch { /* storage may be unavailable */ }
    onClose()
  }
  function navigate(page: 'settings' | 'home') { finish(); onNavigate(page) }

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
