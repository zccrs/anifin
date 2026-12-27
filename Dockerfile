ARG META_IMAGE=ghcr.io/anifin/anifin:meta-20261225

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
    ANIFIN_META_LOCAL_ROOT=/data/meta-local \
    ANIFIN_OFFICIAL_META_ROOT=/data/meta-official/current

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
COPY meta_git /app/meta_git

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
