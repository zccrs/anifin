# GitHub 社区贡献

Anifin 已内置社区 OAuth App 的公开 Client ID，用户可在设置的「GitHub 社区」连接账号。开发者如需使用自己的应用，可在 [GitHub OAuth App](https://github.com/settings/applications/new) 注册应用，启用 Device Flow 和 Expire user access tokens，通过 `ANIFIN_GITHUB_CLIENT_ID` 或管理员设置覆盖 Client ID。设备授权无需在 Anifin 中保存 Client Secret。授权请求 `public_repo`，允许访问公开仓库，包括写入权限。请在授权前阅读 GitHub 的权限提示。

每位懒猫用户单独连接 GitHub。连接后可在作品详情报告错误或编辑贡献，在设置中创建新作品。编辑支持 NFO、分集 sources.json 和图片，预览后确认才会创建 Issue 或 PR。PR 写入用户的派生仓库分支，等待维护者审核。上游变更时需要重新生成草稿。

设置中可单独允许当前小龙猫连接使用该账号。断开 GitHub 会删除本机保存的令牌和小龙猫授权绑定；如需撤销 GitHub 端授权，请到 [GitHub 授权应用设置](https://github.com/settings/applications) 操作。令牌存储于应用数据目录的权限受限文件，备份该目录时请保护备份。

授权页面使用浏览器打开链接。客户端无法打开外部页面时，可复制链接和验证码，在系统浏览器中手动完成授权。

访问令牌到期前会自动使用 refresh token 轮换。刷新令牌失效后需重新连接 GitHub。

## 纠错与证据

在作品海报、简介、标题、演员、视频来源和单集区域，桌面悬停可显示纠错入口，也可右键打开菜单。手机长按区域后选择纠错。弹窗会定位作品或单集，并提供文件选择、NFO 字段编辑和图片预览。没有对应文件时可报告 Issue。

PR 和 Issue 均要求填写受影响资源、当前错误、建议修正，以及公开参考链接或证据图片。图片最多 3 张，每张不超过 2 MB，总计不超过 5 MB。提交前请检查隐私，图片会上传到用户的公开派生仓库，存放在独立的证据分支。报告中的图片链接固定到提交 SHA，方便后续核验。

Anifin 会在正文附上 `anifin.correction.v1` JSON，包含问题类型、目标、现状、建议、来源、证据 SHA-256，以及 PR 文件路径、原始 Git SHA 和新内容 SHA-256。维护者可据此构建审核流程。当前版本不会自动批准或合并 PR，审核时仍需独立验证来源、文件差异和证据。

提交通过运行 Anifin 的服务调用 GitHub API，在用户派生仓库创建 Git 对象和分支，再向元数据仓库创建 PR。服务无需安装 Git 命令。Issue 直接通过 GitHub API 创建。小龙猫使用相同的报告格式，并须在用户确认后提交。
