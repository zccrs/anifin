# 中文版本变更说明

每次发版都要在 `app/changelog.json` 的 `versions` 数组开头增加一项，版本号与 `lzc-manifest.yml`、Git tag 一致；填写日期和面向用户的中文 `changes` 列表。该文件随应用镜像发布，由 `/api/about` 同时提供当前版本说明和历史版本说明。

元数据 Git 同步历史由应用按成功同步前后的作品 catalog 快照生成中文摘要，快照保存在 `/data/meta_catalog_snapshot.json`。首次部署或升级后第一次同步没有旧快照时会说明无法列出逐作品差异；之后每次成功同步均会记录作品新增、修改、删除和季度/分集信息变化。
