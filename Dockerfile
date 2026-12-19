FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    CHASEANIME_PORT=8787 \
    CHASEANIME_CFG=/data/config.json
WORKDIR /app
# 内置只读元数据按目录/季度拆成多个小层，避免单个 1.8GB blob 上传被 registry 截断
COPY builtin_meta/*.json builtin_meta/*.jsonl builtin_meta/*.gz builtin_meta/*.md builtin_meta/REUSE.toml /app/builtin_meta/
COPY builtin_meta/LICENSES /app/builtin_meta/LICENSES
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

RUN pip install --no-cache-dir p115client==0.0.9.6.5.1 python-concurrenttools==0.1.8 segno==1.6.1 \
    -i https://pypi.tuna.tsinghua.edu.cn/simple

COPY app /app/app
COPY skills /app/skills

VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "/app/app/main.py"]
