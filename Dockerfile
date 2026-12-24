FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    CHASEANIME_PORT=8787 \
    CHASEANIME_CFG=/data/config.json \
    ANIFIN_META_LOCAL_ROOT=/data/meta-local \
    ANIFIN_OFFICIAL_META_ROOT=/data/meta-official/current

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir p115client==0.0.9.6.5.1 python-concurrenttools==0.1.8 segno==1.6.1 \
    -i https://pypi.tuna.tsinghua.edu.cn/simple

COPY app /app/app
COPY skills /app/skills
COPY deploy /app/deploy

VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "/app/app/main.py"]

# 打包 LPK 时内嵌的小代码镜像（不含元数据，约 70MB）
FROM base AS lpk-code

# 独立 Docker / 测试使用：把内置元数据按年份/季度分层打进镜像
FROM base AS with-meta

# 单 commit blobless Git 基座（构建前由 CI 生成）
COPY meta_git /app/meta_git

# 元数据由 tools/prepare_meta_layers.py 拆成三层（最终路径完全合并到 /app/builtin_meta）：
#   static: catalog/NFO/图片/cast 等（极少变化，层最大但缓存复用）
#   sources: 每天变化的 *.sources.json（只重建这一小层）
#   danmaku: *.danmaku.json（独立小层）
COPY build_meta/static/ /app/builtin_meta/
COPY build_meta/sources/ /app/builtin_meta/
COPY build_meta/danmaku/ /app/builtin_meta/

# 默认目标：完整独立 Docker 镜像（含内置元数据）；LPK 用 --target lpk-code 只要小代码镜像
FROM with-meta AS final
# 独立部署时占位视频提示流/抽帧需要 ffmpeg；不放进 lpk-code 以免增大懒猫包
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
