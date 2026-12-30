ARG META_IMAGE=ghcr.io/zccrs/anifin-meta:latest

FROM python:3.12-slim AS base

ARG GITHUB_REPOSITORY_OWNER=anifin
ARG GITHUB_REPOSITORY=anifin/anifin
ARG GITHUB_META_REPO=anifin-meta

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    CHASEANIME_PORT=8787 \
    CHASEANIME_CFG=/data/config.json \
    ANIFIN_GITHUB_OWNER=${GITHUB_REPOSITORY_OWNER} \
    ANIFIN_GITHUB_REPO=${GITHUB_REPOSITORY} \
    ANIFIN_META_REPO=${GITHUB_META_REPO} \
    ANIFIN_META_ROOT_DIR=/data/meta-git \
    ANIFIN_OFFICIAL_META_ROOT=/data/meta-git/worktree

WORKDIR /app

RUN apt-get update \
    && (apt-get install -y --no-install-recommends git ca-certificates libfuse2t64 fuse \
        || apt-get install -y --no-install-recommends git ca-certificates libfuse2 fuse \
        || apt-get install -y --no-install-recommends git ca-certificates libfuse2t64 fuse3 \
        || apt-get install -y --no-install-recommends git ca-certificates libfuse2 fuse3) \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir p115client==0.0.9.6.5.1 python-concurrenttools==0.1.8 segno==1.6.1 fusepy==3.0.1 \
    -i https://pypi.tuna.tsinghua.edu.cn/simple

COPY app /app/app
COPY skills /app/skills
COPY deploy /app/deploy
# Normalize the generated metadata base in the image. The build context may
# contain either the standard layout or an older recursively nested package.
COPY meta_git /tmp/meta_git-build
RUN mkdir -p /app/meta_git \
    && BASE=$(find /tmp/meta_git-build -type d -name base.git -print -quit) \
    && if [ -n "$BASE" ]; then \
         ROOT="$(dirname "$BASE")"; \
         cp -a "$BASE" /app/meta_git/base.git; \
         if [ -d "$ROOT/years" ]; then cp -a "$ROOT/years" /app/meta_git/years; fi; \
         COMMIT_FILE="$ROOT/BASE_COMMIT"; \
         if [ -f "$COMMIT_FILE" ]; then cp "$COMMIT_FILE" /app/meta_git/BASE_COMMIT; fi; \
       fi \
    && rm -rf /tmp/meta_git-build

VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "/app/app/main.py"]

# 打包 LPK 时内嵌的小代码镜像（不含元数据，约 70MB）
FROM base AS lpk-code

# 独立 Docker / 测试使用：元数据由 anifin-meta 仓库单独构建成 meta 镜像，
# 本仓库只负责应用代码，不携带元数据打包脚本或 build_meta。
FROM ${META_IMAGE} AS meta

FROM base AS with-meta
COPY --from=meta /app/builtin_meta/ /app/builtin_meta/

# 默认目标：完整独立 Docker 镜像（含内置元数据）；LPK 用 --target lpk-code 只要小代码镜像
FROM with-meta AS final
# 独立部署时占位视频提示流/抽帧需要 ffmpeg；不放进 lpk-code 以免增大懒猫包
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
