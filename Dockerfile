FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    CHASEANIME_PORT=8787 \
    CHASEANIME_CFG=/data/config.json

WORKDIR /app
COPY app /app/app
COPY skills /app/skills
COPY tools/build_builtin_meta.py /app/tools/build_builtin_meta.py

# 内置只读元数据直接打进应用镜像（3 分类：动漫/电影/电视剧，含 NFO/海报/catalog）
RUN python /app/tools/build_builtin_meta.py --catalog /app/app/data/catalog.json.gz --posters /app/app/data/builtin_posters --out /app/builtin_meta \
    && rm -rf /app/app/data/builtin_posters

RUN pip install --no-cache-dir p115client==0.0.9.6.5.1 python-concurrenttools==0.1.8 segno==1.6.1 \
    -i https://pypi.tuna.tsinghua.edu.cn/simple

VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "/app/app/main.py"]
