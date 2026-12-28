# meta_git（构建期生成）

本目录在工作流 `Build Docker image` 的 `Prepare metadata Git base` 步骤中生成：

- `base.git/`：对 `zccrs/anifin-meta` 的 blobless、depth=1 单 commit bare clone，只含 commit/tree 对象（约 3MB），不含历史与文件 blob。
- `BASE_COMMIT`：对应的元数据仓库 commit hash。

运行时由 `app/meta_git.py` 复制到 `/data/meta-official/repo.git` 并从配置仓库增量抓取更新。
代码镜像（`--target lpk-code`）同样在工作流中生成并携带此基座，`code-image.yml` 与 `lpk.yml` 在构建前执行 `Prepare metadata Git base` 步骤。
