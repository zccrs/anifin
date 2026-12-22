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

# 元数据根文件与公共资源（单独一层，极少变更）
COPY builtin_meta/catalog.json.gz builtin_meta/platforms.json /app/builtin_meta/
COPY builtin_meta/tmdb_ids.json builtin_meta/tmdb_pages.jsonl builtin_meta/translation_cache.json \
     builtin_meta/bili_matches.json builtin_meta/xiaoya_matches.json \
     builtin_meta/download_sources_format.md builtin_meta/NOTICE.md \
     builtin_meta/README.md builtin_meta/REUSE.toml /app/builtin_meta/
COPY builtin_meta/LICENSES /app/builtin_meta/LICENSES
COPY builtin_meta/cast /app/builtin_meta/cast
COPY builtin_meta/电影 /app/builtin_meta/电影
COPY builtin_meta/电视剧 /app/builtin_meta/电视剧

# 动漫季度数据按年份分层（更新某年只需重建对应层；其他年份命中缓存）
COPY builtin_meta/动漫/2022年-冬季番 /app/builtin_meta/动漫/2022年-冬季番
COPY builtin_meta/动漫/2022年-春季番 /app/builtin_meta/动漫/2022年-春季番
COPY builtin_meta/动漫/2022年-夏季番 /app/builtin_meta/动漫/2022年-夏季番
COPY builtin_meta/动漫/2022年-秋季番 /app/builtin_meta/动漫/2022年-秋季番
COPY builtin_meta/动漫/2023年-冬季番 /app/builtin_meta/动漫/2023年-冬季番
COPY builtin_meta/动漫/2023年-春季番 /app/builtin_meta/动漫/2023年-春季番
COPY builtin_meta/动漫/2023年-夏季番 /app/builtin_meta/动漫/2023年-夏季番
COPY builtin_meta/动漫/2023年-秋季番 /app/builtin_meta/动漫/2023年-秋季番
COPY builtin_meta/动漫/2024年-冬季番 /app/builtin_meta/动漫/2024年-冬季番
COPY builtin_meta/动漫/2024年-春季番 /app/builtin_meta/动漫/2024年-春季番
COPY builtin_meta/动漫/2024年-夏季番 /app/builtin_meta/动漫/2024年-夏季番
COPY builtin_meta/动漫/2024年-秋季番 /app/builtin_meta/动漫/2024年-秋季番
COPY builtin_meta/动漫/2025年-冬季番 /app/builtin_meta/动漫/2025年-冬季番
COPY builtin_meta/动漫/2025年-春季番 /app/builtin_meta/动漫/2025年-春季番
COPY builtin_meta/动漫/2025年-夏季番 /app/builtin_meta/动漫/2025年-夏季番
COPY builtin_meta/动漫/2025年-秋季番 /app/builtin_meta/动漫/2025年-秋季番
COPY builtin_meta/动漫/2026年-冬季番 /app/builtin_meta/动漫/2026年-冬季番
COPY builtin_meta/动漫/2026年-春季番 /app/builtin_meta/动漫/2026年-春季番
COPY builtin_meta/动漫/2026年-夏季番 /app/builtin_meta/动漫/2026年-夏季番
COPY builtin_meta/动漫/2026年-秋季番 /app/builtin_meta/动漫/2026年-秋季番
COPY builtin_meta/动漫/2027年-冬季番 /app/builtin_meta/动漫/2027年-冬季番
COPY builtin_meta/动漫/2027年-春季番 /app/builtin_meta/动漫/2027年-春季番

# 默认目标：完整独立 Docker 镜像（含内置元数据）；LPK 用 --target lpk-code 只要小代码镜像
FROM with-meta AS final
# 独立部署时占位视频提示流/抽帧需要 ffmpeg；不放进 lpk-code 以免增大懒猫包
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
