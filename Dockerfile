FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    CHASEANIME_PORT=8787 \
    CHASEANIME_CFG=/data/config.json

WORKDIR /app
COPY app /app/app
COPY skills /app/skills

# 内置元数据直接打进应用镜像（应用自带、不可变、随应用更新）
RUN mkdir -p /app/builtin_meta/works && python -c "import gzip,json,os; d=json.loads(gzip.open('/app/app/data/catalog.json.gz','rb').read()); ws=d.get('works') or []; [open('/app/builtin_meta/works/%s.json'%w['id'],'w',encoding='utf-8').write(json.dumps(w,ensure_ascii=False,indent=1)) for w in ws if w.get('id')]; open('/app/builtin_meta/README.txt','w',encoding='utf-8').write('Anifin 应用自带内置元数据（打进应用镜像，不可变，随应用更新）。最终元数据 = 本目录(内置) + 用户配置的元数据目录(优先级更高)。\\n'); print('builtin_meta works', len(ws))" \
    && cp /app/app/data/catalog.json.gz /app/builtin_meta/catalog.json.gz

RUN pip install --no-cache-dir p115client==0.0.9.6.5.1 python-concurrenttools==0.1.8 segno==1.6.1 \
    -i https://pypi.tuna.tsinghua.edu.cn/simple

VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "/app/app/main.py"]
