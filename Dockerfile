FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DISPLAY=:99

WORKDIR /app

COPY requirements.txt /app/requirements.txt

# 国内网络可覆盖：--build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_INDEX_URL=https://pypi.org/simple

# ---- 层 1：虚拟显示与字体 ----
# 抖音私信页必须"有头"运行：无头模式下安全 SDK 会识别环境，二维码不下发、
# 私信浮层也不可用。容器里用 Xvfb 提供虚拟显示，所以必须装 xvfb。
# 中文字体不装的话，好友昵称在页面上会是方块，按昵称精确匹配会全部失败。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        xvfb \
        fonts-noto-cjk \
        fonts-noto-color-emoji \
        ca-certificates \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# ---- 层 2~5：Python 依赖分开装 ----
# 拆层不是为了好看：单层过大会导致镜像推送失败（此前 44MB 的单层就推不上去）
RUN grep -E '^pydantic' /app/requirements.txt > /tmp/req-a.txt \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /tmp/req-a.txt
RUN grep -E '^fastapi' /app/requirements.txt > /tmp/req-b.txt \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /tmp/req-b.txt
RUN grep -E '^(uvicorn|httpx)' /app/requirements.txt > /tmp/req-c.txt \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /tmp/req-c.txt
RUN grep -E '^playwright' /app/requirements.txt > /tmp/req-d.txt \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /tmp/req-d.txt

# ---- 层 6：Chromium 本体与系统运行库 ----
# install-deps 会补齐 libnss3 / libatk / libgbm 等，漏装浏览器直接起不来
RUN python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /ms-playwright

COPY app /app
# 首次启动时由 serve_all.sh 复制到挂载的 etc 目录作为初始配置
COPY config.example.json /app/config.example.json

# 非 root 运行；数据目录由 compose 挂载，运行时创建
RUN useradd --create-home --shell /bin/sh sparkflow \
    && mkdir -p /app/data /app/logs /app/etc /app/var \
    && chown -R sparkflow:sparkflow /app
USER sparkflow

EXPOSE 8787

# 默认同时启动 Xvfb + 调度器 + Web 控制台（fpk 单容器形态）。
# 纯 Web 调试可覆盖：docker run ... sparkflow-nas python main.py --web --host 0.0.0.0
CMD ["sh", "/app/scripts/serve_all.sh"]
