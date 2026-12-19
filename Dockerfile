FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    CHASEANIME_PORT=8787 \
    CHASEANIME_CFG=/data/config.json

WORKDIR /app
COPY app /app/app
COPY skills /app/skills

RUN pip install --no-cache-dir p115client==0.0.9.6.5.1 python-concurrenttools==0.1.8 segno==1.6.1 \
    -i https://pypi.tuna.tsinghua.edu.cn/simple

VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "/app/app/main.py"]
