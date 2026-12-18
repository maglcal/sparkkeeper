# 火花管家（sparkkeeper）

<p align="justify">面向飞牛（fnOS） NAS 的<strong>抖音火花托管服务</strong>。调度骨架与发送通道分离，<code>douyin</code> worker 用浏览器完成「每天给指定好友发一条消息」，另外保留 webhook / 脚本 / 空操作三种通用 worker。</p>

> 应用名：火花管家，安装标识 `sparkkeeper`。仓库目录沿用历史名 `sparkflow-nas`，仅影响开发路径，不影响运行。
> 版本：**0.1.0（首个正式版）**。发布标签规范：`main-v0.1.0`。
> 两种交付形态：① 飞牛（fnOS）**插件包 fpk**（`fpk/` 目录，适合应用中心一键安装）；② **纯 Docker compose**（任意有 Docker 的 NAS / 主机）。




## 先说清楚边界

<p align="justify">火花（抖音的连续互动标识）<strong>只认双方都有发送行为</strong>：连续 3 天互发点亮，中断 24 小时变灰、再断清零。</p>

<p align="justify">程序能做的是<strong>替你完成你自己这一半</strong>——每天定时给指定好友发一条。对方回了，火花续上；对方不回，火花照样断，发再多也没用。</p>

<p align="justify">如果是给自己第二个号续，两个号都托管进本服务、互为好友，才能形成闭环。</p>

<p align="justify">程序不做：验证码识别、设备指纹伪造、请求签名逆向、风控规避。这些既违反平台条款，也会让账号更容易被判异常。用浏览器自动化操作账号<strong>存在限流或封号风险</strong>，请自行评估。</p>




## 能做什么

- 每天到点分发一轮（固定时间点或随机窗口内随机时刻，可配抖动、乱序、间隔）
- 抖音通道：扫码登录（登录态持久化）、按昵称精确定位会话、发消息、**发完回读火花天数**判断当天是否真的续上
- 每个「账号 → 目标」每天最多发一次；不确定结果落 `needs_verification`，当天不重发
- **群聊目标**（目标行勾「群」）：给群每天发一条保活跃；群不计火花，跳过火花回读、标题校验放宽到双向包含，状态表显示「群聊」而非「无火花」
- 发送前只读巡查（worker 健康 + 配置完整性），异常事件通过 webhook 通知
- 状态存 SQLite，带 generation CAS，防止并发/重复提交
- FastAPI + 原生 JS 控制台：扫码、火花状态表、手动执行、历史记录
- 通知支持 **Bark**（公共服务或自建服务端）与通用 Webhook，多通道并行、任一成功即算送达




## 目录结构

```
sparkflow-nas/
├── README.md
├── CHANGELOG.md
├── .env.example              # 环境变量模板（密钥只走这里）
├── requirements.in           # 直接依赖（人读，改这里升级）
├── requirements.txt          # 直接依赖速查表（镜像构建不使用）
├── requirements.lock         # 全量传递依赖 + sha256（镜像构建用，pip --require-hashes）
├── Dockerfile
├── docker-compose.yml        # 纯 Docker 单容器部署（web + 调度器一体）
├── config.json               # 运行时配置（由 config.example.json 复制）
├── app/
│   ├── main.py               # CLI：--doTask / --patrol / --web
│   ├── config.example.json
│   ├── core/
│   │   ├── config.py         # 配置加载 + 校验
│   │   ├── models.py         # 数据模型
│   │   ├── evidence.py       # 证据分级 + 状态判定
│   │   ├── state.py          # SQLite 状态机 + generation CAS
│   │   ├── locks.py          # 账号互斥锁
│   │   ├── scheduler.py      # 核心调度编排
│   │   ├── dispatcher.py     # 统一任务入口
│   │   ├── patrol.py         # 只读巡查
│   │   ├── notifications.py  # 结果通知
│   │   └── workers/          # 可插拔发送端
│   │       ├── base.py / registry.py
│   │       ├── noop_worker.py / webhook_worker.py / script_worker.py
│   ├── webui/
│   │   ├── app.py            # FastAPI 路由 + 鉴权
│   │   └── static/           # index.html / app.js / style.css
│   ├── utils/
│   │   ├── logging.py        # stdout + TRIM_TEMP_LOGFILE
│   │   └── timeutil.py       # 时区 / 窗口判断
│   └── scripts/
│       ├── cron_runner.py    # 常驻定时循环
│       ├── serve_all.sh      # fpk 单容器：调度器 + Web 同启
│       └── run_task.sh       # 一次性任务入口
├── fpk/                      # 飞牛 Docker 类型 fpk 工程
│   ├── manifest / config/ / cmd/ / wizard/
│   ├── ICON.PNG / ICON_256.PNG                # 应用中心图标
│   ├── app/docker/docker-compose.yaml
│   └── app/ui/images/icon_64.png / icon_256.png # 桌面格子图标（缺了桌面就空白）
├── scripts/
│   ├── release.sh            # 一键出包：同步构建机 → 构建 → 推送 → 签名打包 → 取回核对
│   ├── build-fpk.sh          # 打包（含桌面图标校验 + 产物复查）
│   ├── lock-requirements.sh  # 在 python:3.11-slim 里重新生成带 hash 的锁
│   └── cleanup.sh            # 清理旧 dist 包 / 历史镜像 / 构建缓存（默认只列清单）
└── tests/
```


## 快速开始

### 方式一：飞牛 NAS 插件包（推荐）

在飞牛应用中心安装「火花管家」，或手动安装 `sparkkeeper-v0.1.0.fpk`。安装向导会问一个控制台端口，装完桌面出现入口，无需碰命令行。升级配置、登录态都在插件数据目录里，升级不丢。

### 方式二：纯 Docker（任意 NAS / 服务器）

公共镜像（与飞牛插件同源，直接拉）：

```bash
mkdir sparkkeeper && cd sparkkeeper
curl -O https://raw.githubusercontent.com/maglcal/sparkkeeper/main/docker-compose.yml
docker compose up -d
docker compose logs -f
```

- 镜像：`maglcal/sparkkeeper:v0.1.0`（`latest` 跟随最新正式版）
- 先在 `.env` 设置高强度的 `SPARKFLOW_UI_TOKEN`，再启动；首次打开 `http://<主机IP>:8787/?token=你的令牌`，进「账号管理」新建账号并扫码登录，再到「续火花设置」定时间与对象
- 想自己构建：仓库自带 `Dockerfile`，`docker compose build` 即可（依赖已用带 sha256 的 `requirements.lock` 锁定）
- 默认只监听 `127.0.0.1:8787`；要远程访问，把 compose 里的 `SPARKFLOW_BIND_ADDRESS` 改为 `0.0.0.0`（或挂反向代理）。`SPARKFLOW_UI_TOKEN` 为必填，未配置时服务拒绝所有请求
- 飞牛 fpk 形态不发布 TCP 端口：桌面入口接入统一网关，由飞牛校验登录态，应用仅允许管理员通过 Unix Socket 访问

### 出包与维护

```bash
# 一键出包（本机跑，构建/签名在配置了 ssh 别名 docker-server 的构建机上完成）
# 版本号每包必递增（0.1.0-1 → -2 …），DEV 必须与版本后缀一致
VERSION=0.1.0-1 DEV=1 ./scripts/release.sh

# 升级依赖：改 requirements.in → 重新生成锁 → 同步改 requirements.txt 速查表
sh scripts/lock-requirements.sh

# 清理：默认只列清单，确认后加 --apply 才动手
./scripts/cleanup.sh
./scripts/cleanup.sh --apply
```

`release.sh` 每个耗时步骤都在构建机后台起、写 `*.done` 记录退出码，本机用短连接轮询——避免构建期 ssh 长连接被重置导致任务中断。打包脚本会校验 `fpk/app/ui/images/` 的两个桌面图标存在且与根图标一致，并在产物 `app.tgz` 里复查一遍，缺一个就直接失败（0.2.0-35 曾因同步时排除 `*.png` 导致桌面图标空白）。

**手动执行一轮**：页面点「立即执行一轮」后进入后台任务，可随时点「放弃本轮」停止后续目标（已发送的不回滚）。服务端默认 15 分钟超时（`SPARKFLOW_RUN_TIMEOUT_SECONDS`），即使浏览器动作卡死，轮询也会返回终态让界面脱离「执行中…」。

设了令牌后，浏览器打开 `http://<地址>:8787/?token=你的令牌` 一次即可（会换成一个
HttpOnly cookie，之后正常访问，二维码图片也能显示）；脚本用
`Authorization: Bearer <令牌>`。所有写接口都要求同源，跨站页面发起的请求一律拒绝。

通知凭据（Bark deviceKey、Webhook 地址）不进 `config.json`，统一存在运行目录的
`secrets.json`（0600）；也可以改用环境变量 `SPARKFLOW_BARK_DEVICE_KEY` /
`SPARKFLOW_NOTIFY_WEBHOOK_URL`，环境变量优先级更高。

## 抖音通道（续火花）

**入口是个人号的私信，不是创作者中心。** 火花存在好友一对一聊天里：连续 3 天双向互动才点亮，断 24 小时转灰、再断清零。所以程序只能完成「自己这一半」，对方不回，火花照样断——这是平台规则，不是实现问题。

### 扫码登录

控制台选账号 →「扫码登录」→ 手机抖音扫码。二维码在后台的虚拟显示里渲染，前端只负责显示图片：

- 二维码约 8~20 秒才渲染，早截图会拿到「空框 + logo」的假阴性
- 单张码只展示 90 秒就自动换新码（抖音自己的码约 2 分钟失效），整个扫码窗口 10 分钟
- 登录成功以 cookie 里出现 `sessionid` / `sessionid_ss` / `sid_tt` 为准；`passport_csrf_token` 未登录也存在，拿它判断会误判

### 二次验证（短信 / 手机确认）

开了二次验证的账号，扫码之后不会直接登录，会被拦到验证页。程序把这一步当成独立状态 `verify` 处理：

- **不绕过**：验证必须由账号主人完成，程序只负责让你看得见、填得进去
- 控制台会把容器里的真实页面截成图（JPEG，约 2 秒一张）推到弹窗里，卡在哪一步一眼能看到
- 短信验证码可以直接在弹窗里输入，由后台代填并提交（Playwright 的同步 API 不是线程安全的，请求线程只放一个待办，浏览器线程下一轮执行）
- 验证阶段**不会**按扫码超时判死：每轮把截止时间续 5 分钟，扫码窗口过期了也还能继续验证
- 验证完成后同样以 `sessionid` 出现为准，落盘到 profile 才会 `state=ok`

判断「是不是到了验证页」有个坑：登录弹窗自己（手机号登录 tab）就带一个 `请输入验证码` 输入框，按输入框判断会把**正常等码页**误判成验证页，前端于是把二维码藏了、只推验证画面，用户就卡住了。现在以「我们发出的那张二维码还挂在页面上」为主判据——扫完码它会被替换掉，比任何文案都可靠。

### 容器里为什么必须有 Xvfb

抖音登录页有环境检测，无头模式下二维码根本不下发，页面只剩空框。所以容器里跑的是**有头** Chromium + Xvfb 虚拟屏。

五个实测坑，排查时按顺序看：

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 日志报 `Missing X server or $DISPLAY` | 容器 restart 保留了可写层，上一轮 Xvfb 已被杀，但 `/tmp/.X11-unix/X99` 这个 socket 文件还在，按「文件存在」判断会误以为显示可用 | 已修：改成真连一次 socket 才算活，启动失败时清僵尸文件并重启 Xvfb；手工排查可用 `docker exec <容器> python -c "from core.douyin.display import display_status; print(display_status())"` |
| 90 秒拿不到二维码 | 先开首页再点「消息」入口，首页没加载完时点击不弹登录框；且 `?modal_id=login` 会重定向到 `/jingxuan`，弹层压在全站最重的信息流上，慢机渲染被抢；另外弹层本身 4.9~20 秒才出，固定等 2.5 秒查一次会把没弹层误判死 | 已修：进 `user/self`（未登录自动弹层，页面轻，实测码快 3 倍），每级入口**轮询等够**（20/35/12 秒）再判，弹窗不开回退 `?modal_id=login`，再回退点右上角登录按钮；登录页图片全拦（码是 data: 内嵌不走网络，实测照常出码可扫）；日志会打出命中哪级入口和当前 URL |
| 二维码抓到一半失败 | 页面里 `data:` 图片不止一张（头像、小图标），只取第一张会挑错 | 已修：遍历候选按 naturalWidth>150 挑 |
| 点「重新开始」后一直卡在"浏览器槽位被占用" | 旧会话取消时只立标志，要等它当前的 goto/wait（最长 45 秒）返回、浏览器关闭落盘才释放槽位，新会话只能排队干等 | 已修：取消时直接结束该账号的浏览器进程（按 profile 路径匹配，先 SIGTERM 后 SIGKILL），旧线程秒级释放槽位；等槽位超 15 秒会每 15 秒打一行进度日志 |
| **装了新包，行为还是旧的** | fpk 升级不拉镜像（升级回调是空脚本），compose 默认 `pull_policy=missing`——镜像 tag 没变时本地已有旧镜像，直接拿旧的起容器；同 tag 反复出包必然踩（2026-12-07 实锤：登录换入口的包装了，跑的还是旧镜像） | 先确认：`docker exec <容器> grep -c "user/self" /app/core/douyin/client.py`，0 就是旧代码；应急 `docker pull <镜像>:<tag>` 后重启应用。根治已改 release.sh：正式版镜像 tag 带时间戳（`v0.1.0-bYYYYMMDDHHMMSS`），每次构建 tag 必变，升级必拉新 |

容器自检（怀疑起不来时先跑它，退出码 0 通过 / 2 无二维码 / 3 Xvfb 失败 / 4 Chromium 失败）：

```bash
docker cp scripts/probe_container.py <容器>:/tmp/probe.py
docker exec <容器> python /tmp/probe.py --out /out/probe --qr-wait 60
```

## 配置 Bark 通知

> 0.2.0-8 起可直接在控制台的「通知设置」中配置 Bark / Webhook、订阅事件并发送测试通知。页面保存的凭据位于本机私有 `config.json`；环境变量仍优先。以下为环境变量方式的手工配置说明。

1. 在 `.env` 填两项（不要写进 `config.json`）：

   ```ini
   SPARKFLOW_BARK_BASE_URL=https://api.day.app   # 公共服务；自建填 http(s)://你的地址
   SPARKFLOW_BARK_DEVICE_KEY=你的设备key
   ```

2. 在 `config.json` 的 `notifications` 里启用 Bark 通道并订阅事件：

   ```json
   "notifications": {
     "enabled": true,
     "channels": {
       "bark": {
         "enabled": true,
         "baseUrlEnv": "SPARKFLOW_BARK_BASE_URL",
         "deviceKeyEnv": "SPARKFLOW_BARK_DEVICE_KEY",
         "group": "sparkflow",
         "level": "active"
       }
     },
     "events": ["task.failed", "patrol.failed", "daily.summary"]
   }
   ```

3. 可选字段：`title`（覆盖标题）、`sound`、`icon`、`level`（active/timeSensitive/passive/critical）。`config.json` 里只写环境变量名，key 与地址不落盘。

通道逻辑：Bark 走 V2 `POST {base}/push`，key 放在 body 里，公共服务与自建服务端都适用；Webhook 仍可同时启用，多通道任一成功即算送达。日志只记录通道名与成败，不打印地址、key 或正文。

手动触发：

```bash
docker compose run --rm task python main.py --doTask --force
docker compose run --rm task python main.py --patrol
```

## 新增 worker

1. 在 `app/core/workers/` 新建类，继承 `Worker`，实现 `health_check()` 和 `send()`。
2. `send()` 返回 `SendResult(ok, evidence, detail)`。`evidence` 必须诚实：能拿到服务端业务确认才写 `server_confirmed`，只有 HTTP 2xx 这类回执写 `receipt_only`，拿不到就写 `none`（结果会落 `needs_verification`）。
3. 在 `registry.py` 的 `_FACTORIES` 注册，在 `config.json` 的 `workers` 段启用。
4. 凭据通过 `env_secret("YOUR_ENV_NAME")` 读取，配置里只写环境变量名。

## 配置要点

- `dispatch.dailyTime`：固定发送时间点（默认 09:00）。
- `dispatch.windowStart` / `dispatch.windowEnd`：随机时间窗口（如 `09:00`–`11:00`）。配置后每天在窗口内给每个账号随机抽一个时刻发送，抽签当天只抽一次并落盘（容器重启不重抽）；两个字段必须成对且都是合法 `HH:MM` 才生效，支持跨零点（如 `22:00`–`06:00`），留空则退回 `dailyTime` 单点模式。
- `dispatch.jitter`：账号启动延迟、目标间隔的随机区间，避免固定节奏。
- `dispatch.maxAttemptsPerDay`：单个目标每天最大尝试次数。
- `dispatch.retryGapMinutes`：失败后隔多久才允许再试（默认 20 分钟）。定时器一分钟一轮，设 0 会让重试挤在几分钟内烧完。
- `workers.douyin.messages`：消息池，文字存字符串、原生表情存 `{"type":"sticker","name":"比心"}`；每个目标每天按天随机挑一条（同一天重试内容不变），目标级 `payload.text`/`payload.sticker` 优先于池子。
- `payload.group`：true 表示该目标是群聊（保活跃用途），发送时跳过火花回读、放宽标题校验；设置页目标行的「群」勾选框即写这个字段。
- `patrol.offsetMinutesBeforeWindow`：预留字段，巡查目前每轮都跑。
- `storage`：只写环境变量名，不写实际密钥。

完整说明见 `docs/architecture.md` 与 `docs/compatibility.md`。

## 许可与边界

<p align="justify">本项目按 <strong>PolyForm Noncommercial 1.0.0</strong> 授权（见 <a href="LICENSE">LICENSE</a>）：个人自用、学习、分享免费；<strong>未经作者书面许可，不得将本项目或其衍生品用于任何商业目的</strong>（含二次开发后商业分发、收费部署、商业服务集成）。</p>

<p align="justify">程序不做：验证码识别、设备指纹伪造、请求签名逆向、风控规避。用浏览器自动化操作账号存在限流或封号风险，请自行评估；请勿用于违反目标服务条款的用途。</p>




## 最近更新

- **0.1.0 首个正式版**：抖音火花托管全链路落地（扫码登录含二次验证、定时发送、回读火花天数、防重复），执行后台化 + 可随时「放弃本轮」+ 超时收尾，跨站防护/账号名清理/密钥文件收紧，依赖 hash 锁定，桌面图标打包校验，关于页署名与赞赏合并一排。发布形态拆分为飞牛插件包 fpk 与纯 Docker compose 两条线。
- 0.1.0 骨架期：调度骨架、可插拔 worker、状态机/CAS、只读巡查、通知、Web 控制台与容器化部署；飞牛 fpk 打包工程；Bark 通道多通道并行送达。

---

<p align="justify"><b>作者与版权</b></p>

<p align="justify">本项目由<strong>许诺</strong>（GitHub：<a href="https://github.com/maglcal">@maglcal</a>）独立开发与维护。© 2026 许诺（maglcal），保留所有权利；除 <a href="LICENSE">PolyForm Noncommercial 1.0.0</a> 明确授予的权利外，使用本项目需另行获得作者书面许可。</p>

<p align="right"><i>「很庆幸曾经遇见你，遗憾的是只是遇见你。」</i></p>
<p align="right"><i>—— 许诺</i></p>
