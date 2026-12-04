# 更新日志

## 最近更新

- 大幅降低内存占用，针对 4G 小主机优化：抓取全部好友时容器内存峰值从 1616MB 降到 1071MB（约降三分之一），耗时从 63 秒降到 33 秒。做法是关掉虚拟屏下无用的 GPU/软件渲染、把 GPU 并入主进程、拦掉抓取时不需要的图片/字体/第三方 iframe，并限制渲染进程数与 V8 堆；虚拟屏与视口降到 1280×800，共享内存降到 256MB，浏览器并发默认只允许 1 个。控制台查登录态改为直接读 profile 里的 Cookie 数据库，不再为此启动整个浏览器。
- 修复重装/升级后「配置里没有抖音账号」、扫码按钮全灰：旧版把示例配置留在持久化 etc 目录，升级只在文件缺失时才复制默认值，于是一直读到 demo 账号（worker=noop）与旧时间窗；现在容器启动会自动识别旧结构并迁移（补 douyin worker 与默认抖音账号、时间窗转每天一个时间点、一天一条），迁移前备份原文件为 config.json.bak-时间戳。
- 页面新增「+ 新建账号」：配置里没有抖音账号时可直接在页面创建，不必再进容器改 JSON。
- 彻底修复二次验证卡在验证方式选择页：此前自动代点依赖页面文案精确等于「双重验证」，实测多个验证字样并存时永远匹配不上、短信一直不发；改为每轮验证都尝试代点「短信验证码」（已在输码页/点够次数自动跳过），并新增「发送短信验证码」手动按钮兜底——自动识别失败时用户点一下即可让程序代点并触发短信，收到后填码提交完成登录。
- 修复浏览器因 profile 锁残留起不来（二维码空白）：上次异常退出留下 Chromium SingletonLock，启动报「Chromium is already running / profile appears to be in use」直接失败；现在启动失败时自动识别并清理 Singleton 锁文件后重试，实测可自愈。
- 续火花定时大幅简化：由「时间窗口 + 每 N 分钟轮询 + 每天最多 2 次」改为「每天一个时间点、每位好友每天一条」，更符合火花规则，旧配置自动迁移平滑升级。
- 抖音登录链路加固：完整支持扫码、手机确认与二次验证（短信验证码代填），登录态持久化可长期复用；好友火花状态改为异步全量抓取，控制台直接读页面标识。
- 0.1.0 首个可交付版：落地调度骨架、可插拔 worker 接口与三个示例实现、SQLite 状态机与 generation CAS、只读巡查、通知、FastAPI 控制台和容器化部署；新增 Bark 通知通道（公共服务/自建服务端，V2 /push），与通用 webhook 多通道并行送达；修复 WAL 连接未关闭导致的 Windows 文件占用问题。

## 0.2.0-5

- **内存优化（4G 小主机专项）**：同一台 4G 机器实测，抓取全部好友时的容器内存峰值 **1616MB → 1071MB（降 34%）**，耗时 63 秒 → 33 秒。
  - Chromium 关掉虚拟屏下无用的 GPU 与软件光栅化，并把 GPU 逻辑并入浏览器进程（独立 gpu-process 实测 127MB）。
  - 抓取时拦掉图片、字体和非抖音域的 iframe 文档（第三方 iframe 会单独占一个约 160MB 的渲染进程）；登录页只拦视频，二维码与验证码不受影响。
  - 关掉音频服务独立进程、多余 zygote、后台联网/组件更新/同步等常驻服务，限制渲染进程数与 V8 堆，磁盘缓存降到 64MB。
  - 虚拟屏与视口 1440×900 → 1280×800；容器 `shm_size` 512MB → 256MB。
  - 浏览器并发默认限制为 1（`SPARKFLOW_BROWSER_CONCURRENCY` 可调）：4G 机器上两个 Chromium 同时跑基本必挂。
- **登录态检查不再起浏览器**：直接只读 profile 的 Cookies SQLite 判断 `sessionid`，毫秒级；读不到时才回退起浏览器确认。

## 0.2.0（开发中）

- 简化**续火花定时**：去掉 `startHour/endHour/intervalMinutes` 时间窗口与"每天最多 2 次"，改为单一 `dailyTime`（默认 09:00）——每天到点给每位选中好友各发一条，当天已发不重复；`config.py` 新增旧配置自动迁移，容器首次启动补发当天一条

- 新增**二次验证处理**：开了二次验证的账号扫码后会被拦在验证页，现在作为独立状态 `verify` 处理——控制台推送容器内真实页面截图、支持短信验证码代填提交、验证期间自动续期不判超时；不做任何绕过，验证仍由账号主人完成
- 修复**验证页误判**：登录弹窗（手机号登录 tab）自带「请输入验证码」输入框，按输入框判断会把正常等码页当成验证页，导致二维码被藏、扫码卡住；改以「发出的二维码是否还在页面上」为主判据
- 新增 `/api/douyin/login/screen/{token}`（验证页实时画面）与 `/api/douyin/login/code/{token}`（代填验证码），登录接口支持 `force=true` 强制换一轮

- 抖音通道改为**真实续火花**：网页版私信浮层（首页 `im-entry`）而不是创作者中心，火花天数与点亮状态直接读页面 DOM（`streakContainer` / `commonStreakicon`），不再靠本地记录推断
- 容器内用 Xvfb 跑有头 Chromium：无头模式会被安全 SDK 识别，二维码不下发
- 新增扫码登录：后台起浏览器、把二维码解成 PNG 给控制台显示，扫码成功以 `sessionid` 系列 cookie 为准（`passport_csrf_token` 未登录也存在，不能当标志）
- 新增 `scripts/probe_container.py` 容器自检：环境指纹、网络、二维码渲染，退出码分档，排查"起不来"时先跑它
- 修复显示层误判：容器 restart 会保留可写层，上一轮 Xvfb 已被杀但 `/tmp/.X11-unix/X99` 还在，按"socket 文件存在"判断会把僵尸 socket 当成可用显示，浏览器随后报 `Missing X server`；现改为**真连一次 socket**、清理僵尸 socket/锁文件，并在启动失败时强清重启一次
- 二维码自动换码：单张二维码展示超过 90 秒或页面提示"已失效"时自动重载换新码，扫码窗口从 5 分钟放宽到 10 分钟，避免用户扫到过期码白扫

## 0.1.0

- 新增 `core/`（配置、状态、锁、调度、巡查、通知）、`webui/`、`utils/`、`scripts/` 分层
- 新增 `noop` / `webhook` / `script` 三个示例 worker 与注册表
- 新增每日窗口、抖动、随机化、单目标每天一次、待核验不重发等调度约束
- 新增 `docker-compose.yml`（web / scheduler / task）与 `Dockerfile`
- 新增 Bark 通知通道：V2 REST `POST {base}/push`，device_key/title/body 从环境变量读取，支持公共服务与自建服务端；通知层改为多通道分发，任一成功即送达
- 新增飞牛 Docker 类型 fpk 工程：`fpk/`（manifest / config / cmd / wizard / app/docker / app/ui）+ `scripts/build-fpk.sh`（注入镜像与版本），单容器同启调度器与 Web
- 新增 `app/scripts/serve_all.sh`，Dockerfile CMD 改为该脚本
- 新增 `docs/fpk-build.md`（镜像推送、打包、签名、安装、限制）
- 新增单元测试 8 项（含 Bark payload、凭据缺失、非法 URL、事件订阅、多通道回退）
- 发布镜像 `maglcal/sparkkeeper:v0.1.0`（公开，digest `sha256:060f9e27…`）；新增 `scripts/publish-image.sh` 与 `.dockerignore`
- 修复容器内调度器启动即崩：`serve_all.sh` 以脚本方式运行时 `sys.path` 缺少 `/app`，导致 `ModuleNotFoundError: No module named 'core'`，现显式导出 `PYTHONPATH=/app`
- 镜像瘦身与稳定性：`uvicorn[standard]` 改为纯 `uvicorn`（去掉 uvloop/httptools/watchfiles 等编译扩展），依赖拆成多个小层（最大层 44.5MB → 11MB），大幅降低推送失败率
- 已用飞牛开发者证书完成签名打包（dev_e08595eb50，2026-12-03 签发），产物 `dist/sparkkeeper_0.1.0_x86.fpk`
- compose 镜像引用由占位符 `__IMAGE__` 改为写死的真实地址，避免漏注入时装出坏包；`build-fpk.sh` 同时兼容两种形态，签名改为默认开启
- 应用更名为「火花管家」，安装标识 `sparkflow-nas` → `sparkkeeper`（安装路径、容器名、data-share、桌面入口同步变更）；镜像同步为 `maglcal/sparkkeeper:v0.1.0`（与旧名同 digest `sha256:060f9e27…`，层未重传）
- 图标重做：液体玻璃球体 + 火焰 + 环形箭头（寓意持续不断），分层合成光斑底、半透明玻璃体、顶部镜面高光、边缘折光与斜向反射条；弃用 fnpack 模板自带的飞牛官方图标（不可作第三方应用图标）；生成脚本 `scripts/make_icons.py`
- Dockerfile 新增 `PIP_INDEX_URL` 构建参数，便于国内网络切换 PyPI 源
