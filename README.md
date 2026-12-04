# 火花管家（sparkkeeper）

面向飞牛（fnOS） NAS 的**抖音火花托管服务**。参考 `halfwaystudent/douyin-sparkflow` 的分层与代码组织方式独立重写：调度骨架与发送通道分离，`douyin` worker 用浏览器完成「每天给指定好友发一条消息」，另外保留 webhook / 脚本 / 空操作三种通用 worker。

> 应用名：火花管家，安装标识 `sparkkeeper`（安装路径 `/var/apps/sparkkeeper`）。仓库目录沿用 `sparkflow-nas`，与安装标识不一致，仅影响开发路径，不影响运行。
> 版本：0.2.0。发布标签规范：`main-v0.2.0`。
> 交付形态：飞牛 **Docker 类型 fpk**（`fpk/` 目录）+ 可直接运行的 Docker compose。打包步骤见 `docs/fpk-build.md`。

## 先说清楚边界

火花（抖音的连续互动标识）**只认双方都有发送行为**：连续 3 天互发点亮，中断 24 小时变灰、再断清零。

程序能做的是**替你完成你自己这一半**——每天定时给指定好友发一条。对方回了，火花续上；对方不回，火花照样断，发再多也没用。

如果是给自己第二个号续，两个号都托管进本服务、互为好友，才能形成闭环。

程序不做：验证码识别、设备指纹伪造、请求签名逆向、风控规避。这些既违反平台条款，也会让账号更容易被判异常。用浏览器自动化操作账号**存在限流或封号风险**，请自行评估。

## 能做什么

- 按每日时间窗口轮询，在窗口内按配置分发任务（可配抖动、随机化、间隔）
- 抖音通道：扫码登录（登录态持久化）、按昵称精确定位会话、发消息、**发完回读火花天数**判断当天是否真的续上
- 每个「账号 → 目标」每天最多发一次；不确定结果落 `needs_verification`，当天不重发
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
├── requirements.txt
├── Dockerfile
├── docker-compose.yml        # web / scheduler / task 三个 service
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
│   └── app/docker/docker-compose.yaml
├── scripts/build-fpk.sh      # 注入镜像 + 版本并打包
└── tests/
```

分层对应关系：`core/`↔上游 `core/`，`webui/`↔上游 `webui/`，`utils/`↔上游 `utils/`，`scripts/`↔上游 `scripts/`。差异：砍掉登录态/浏览器自动化/多用户/加密存储，替换为 worker 抽象。

## 快速开始

已发布镜像（公开，可直接拉）：

- `maglcal/sparkkeeper:v0.1.0`
- `maglcal/sparkkeeper:latest`
- digest `sha256:060f9e27…f8d3a`（两者同一镜像）

本机构建：

```bash
cp app/config.example.json config.json
cp .env.example .env          # 按需填写；密钥只放这里
docker compose up -d --build
docker compose logs -f web
```

直接用已发布镜像（不本地构建）：把 compose 里各 service 的 `build:` 换成 `image: maglcal/sparkkeeper:v0.1.0`。

Web 控制台默认只在 `127.0.0.1:8787` 监听。要远程访问，设置 `SPARKFLOW_UI_TOKEN` 并把 `SPARKFLOW_BIND_ADDRESS` 改为 `0.0.0.0`，或挂到飞牛反向代理后。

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

三个实测坑，排查时按顺序看：

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 日志报 `Missing X server or $DISPLAY` | 容器 restart 保留了可写层，上一轮 Xvfb 已被杀，但 `/tmp/.X11-unix/X99` 这个 socket 文件还在，按「文件存在」判断会误以为显示可用 | 已修：改成真连一次 socket 才算活，启动失败时清僵尸文件并重启 Xvfb；手工排查可用 `docker exec <容器> python -c "from core.douyin.display import display_status; print(display_status())"` |
| 90 秒拿不到二维码 | 先开首页再点「消息」入口，首页没加载完时点击不弹登录框 | 已修：直接进 `?modal_id=login`，弹窗不开再回退点登录按钮 |
| 二维码抓到一半失败 | 页面里 `data:` 图片不止一张（头像、小图标），只取第一张会挑错 | 已修：遍历候选按 naturalWidth>150 挑 |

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

- `dispatch.window`：`startHour`/`endHour` 支持跨零点（如 22→6）；`intervalMinutes` 是轮询频率。
- `dispatch.jitter`：账号启动延迟、目标间隔的随机区间，避免固定节奏。
- `dispatch.maxAttemptsPerDay`：单个目标每天最大尝试次数。
- `patrol.offsetMinutesBeforeWindow`：预留字段，巡查目前每轮都跑。
- `storage`：只写环境变量名，不写实际密钥。

完整说明见 `docs/architecture.md` 与 `docs/compatibility.md`。

## 许可与边界

本仓库为独立重写，未复制上游代码；设计思路参考上游项目结构。上游采用 PolyForm Noncommercial 1.0.0，本骨架仅在其允许的思路参考范围内使用。本骨架不含任何针对特定平台的自动化、登录态维护或环境指纹处理逻辑，请勿用于违反目标服务条款的用途。

## 最近更新

- 0.1.0 首个可交付版：调度骨架、可插拔 worker、状态机/CAS、只读巡查、通知、Web 控制台与容器化部署到位；新增飞牛 Docker 类型 fpk 打包工程（`fpk/` + 构建脚本）；通知新增 Bark 通道（公共服务/自建服务端，V2 /push），多通道并行送达。
