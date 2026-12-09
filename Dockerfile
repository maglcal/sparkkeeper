FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DISPLAY=:99

WORKDIR /app

# 生产镜像只用带 hash 的锁文件：直接依赖 + 全部传递依赖都精确到版本并校验
# sha256，换台机器、隔一个月构建装的都是同一套（requirements.txt 仅作人读速查）。
# 重新生成：在装有 Docker 的主机跑 sh scripts/lock-requirements.sh
COPY requirements.lock /app/requirements.lock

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

# ---- 层 2：Python 依赖（带 hash 校验，一次装完）----
# --require-hashes 必须一次喂完整的 lock：拆层会丢掉多行 --hash= 行，
# 且 pip 会把没出现在本次 -r 里的传递依赖当成「未固定版本」直接拒绝。
# 早前拆成 4 层是因为 ACR 推送报 unknown manifest class——后来查明根因是
# OCI provenance/sbom（构建侧已用 --provenance=false --sbom=false 关闭），
# 不是层大小；现在单层 Python 依赖 + 单独的 Chromium 层即可稳定推送。
RUN pip install --no-cache-dir --require-hashes -i "$PIP_INDEX_URL" \
        -r /app/requirements.lock

# ---- 层 6：Chromium 本体与系统运行库 ----
# install-deps 会补齐 libnss3 / libatk / libgbm 等，漏装浏览器直接起不来
RUN python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /ms-playwright

# 单独一层装降权工具：entrypoint 用 setpriv 从 root 切回应用用户。
# 放这里而不是第一个 apt 层，避免改了它就把 pip / Chromium 的缓存全作废。
RUN apt-get update \
    && apt-get install -y --no-install-recommends util-linux \
    && rm -rf /var/lib/apt/lists/*

COPY app /app
# 首次启动时由 serve_all.sh 复制到挂载的 etc 目录作为初始配置
COPY config.example.json /app/config.example.json

# 默认非 root 运行；飞牛包会以 root 起（见 entrypoint），对齐挂载目录属主后降权。
RUN useradd --create-home --shell /bin/sh sparkflow \
    && mkdir -p /app/data /app/logs /app/etc /app/var/home \
    && chown -R sparkflow:sparkflow /app
USER sparkflow

EXPOSE 8787

# 入口负责：root 时对齐挂载卷属主 → 降权 → 执行 CMD。
# 飞牛的 data-share 目录是 root 建的，不修属主会在写 .browser.lock 时 EACCES。
ENTRYPOINT ["sh", "/app/scripts/entrypoint.sh"]

# 默认同时启动 Xvfb + 调度器 + Web 控制台（fpk 单容器形态）。
# 纯 Web 调试可覆盖：docker run ... sparkflow-nas python main.py --web --host 0.0.0.0
CMD ["sh", "/app/scripts/serve_all.sh"]
