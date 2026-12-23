import { useEffect, useRef, useState } from 'react'

const STORAGE_KEY = 'anifin_onboarding_v2'

export function hasSeenOnboarding() {
  try { return localStorage.getItem(STORAGE_KEY) === 'done' } catch { return false }
}

const steps = [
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
    title: '管理季度元数据',
    description: '在设置中添加或更新季度，按最低评分、儿童内容和 R18 过滤作品。',
    flow: ['选季度', '更新资料', '查看进度'],
    detail: '在下载页可以暂停、继续或取消元数据任务。删除季度链接不会删除已复制到用户库的资料。',
  },
  {
    title: '开始追番',
    description: '打开作品详情，选择发布渠道和需要补齐的历史季度。追番页也可以立即检查更新。',
    flow: ['选作品', '追番', '自动入库'],
    detail: '在 Jellyfin 中收藏元数据作品也会触发追番。用户库扫描到对应作品后，收藏会转移过去。',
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
