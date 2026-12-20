FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    CHASEANIME_PORT=8787 \
    CHASEANIME_CFG=/data/config.json

WORKDIR /app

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

# 独立 Docker / 测试使用：把内置元数据打进镜像
FROM base AS with-meta

COPY builtin_meta/*.json builtin_meta/*.jsonl builtin_meta/*.gz builtin_meta/*.md builtin_meta/REUSE.toml /app/builtin_meta/
COPY builtin_meta/LICENSES /app/builtin_meta/LICENSES
COPY builtin_meta/cast /app/builtin_meta/cast
COPY builtin_meta/电影 /app/builtin_meta/电影
COPY builtin_meta/电视剧 /app/builtin_meta/电视剧
COPY ["builtin_meta/动漫/2022年-冬季番", "/app/builtin_meta/动漫/2022年-冬季番"]
COPY ["builtin_meta/动漫/2022年-夏季番", "/app/builtin_meta/动漫/2022年-夏季番"]
COPY ["builtin_meta/动漫/2022年-春季番", "/app/builtin_meta/动漫/2022年-春季番"]
COPY ["builtin_meta/动漫/2022年-秋季番", "/app/builtin_meta/动漫/2022年-秋季番"]
COPY ["builtin_meta/动漫/2023年-冬季番", "/app/builtin_meta/动漫/2023年-冬季番"]
COPY ["builtin_meta/动漫/2023年-夏季番", "/app/builtin_meta/动漫/2023年-夏季番"]
COPY ["builtin_meta/动漫/2023年-春季番", "/app/builtin_meta/动漫/2023年-春季番"]
COPY ["builtin_meta/动漫/2023年-秋季番", "/app/builtin_meta/动漫/2023年-秋季番"]
COPY ["builtin_meta/动漫/2024年-冬季番", "/app/builtin_meta/动漫/2024年-冬季番"]
COPY ["builtin_meta/动漫/2024年-夏季番", "/app/builtin_meta/动漫/2024年-夏季番"]
COPY ["builtin_meta/动漫/2024年-春季番", "/app/builtin_meta/动漫/2024年-春季番"]
COPY ["builtin_meta/动漫/2024年-秋季番", "/app/builtin_meta/动漫/2024年-秋季番"]
COPY ["builtin_meta/动漫/2025年-冬季番", "/app/builtin_meta/动漫/2025年-冬季番"]
COPY ["builtin_meta/动漫/2025年-夏季番", "/app/builtin_meta/动漫/2025年-夏季番"]
COPY ["builtin_meta/动漫/2025年-春季番", "/app/builtin_meta/动漫/2025年-春季番"]
COPY ["builtin_meta/动漫/2025年-秋季番", "/app/builtin_meta/动漫/2025年-秋季番"]
COPY ["builtin_meta/动漫/2026年-冬季番", "/app/builtin_meta/动漫/2026年-冬季番"]
COPY ["builtin_meta/动漫/2026年-夏季番", "/app/builtin_meta/动漫/2026年-夏季番"]
COPY ["builtin_meta/动漫/2026年-春季番", "/app/builtin_meta/动漫/2026年-春季番"]
COPY ["builtin_meta/动漫/2026年-秋季番", "/app/builtin_meta/动漫/2026年-秋季番"]
COPY ["builtin_meta/动漫/2027年-冬季番", "/app/builtin_meta/动漫/2027年-冬季番"]
COPY ["builtin_meta/动漫/2027年-春季番", "/app/builtin_meta/动漫/2027年-春季番"]

# 默认目标：完整独立 Docker 镜像（含内置元数据）；LPK 用 --target lpk-code 只要小代码镜像
FROM with-meta AS final
