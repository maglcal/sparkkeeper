# 兼容性问题与错误处理要点

## 飞牛（fnOS）兼容性

1. **Docker 类型 fpk**：本项目按飞牛官方 Docker 类型 fpk 交付（`fnpack create --template docker` 同构），`fpk/` 目录含 manifest / config / cmd / wizard / app/docker / app/ui。飞牛不现场构建镜像，镜像需预先构建并推送到仓库，构建脚本在打包时注入。容器内部同时跑调度器与 Web（单容器），由 appcenter 按 compose 拉起。签名打包须在 Linux/飞牛设备上做（Windows fnpack 1.3.3 打包已知失败）。未签名包仅可本地调试，上架必须用开发者证书签名。

2. **CPU 架构与内存**：`python:3.11-slim` 官方镜像支持 x86_64 / arm64。但抖音通道需要 Playwright 的 Chromium，官方只提供 x86_64 / arm64 两个构建，飞牛 x86 机型可直接用；ARM 机型镜像体积与内存占用都会更紧张。**单个 Chromium 实例常驻约 300–800MB**，加上 Xvfb 与 Python 进程，建议宿主至少 2GB 可用内存；4GB 机型只跑单账号勉强可行，多账号串行执行（同一时刻只开一个浏览器）。

3. **必须"有头"运行**：抖音登录页与私信页有字节的安全 SDK 做环境检测（`uc-secure-tool-detect` / `uc-secure-plugin-detect`）。无头模式下**二维码不下发**（页面只剩空框）、私信浮层也无法正常使用。容器内由 `serve_all.sh` 启动 `Xvfb :99` 提供虚拟显示，`DISPLAY` 已在镜像里设为 `:99`。不要在配置里打开 headless，否则登录与发送都会失败。

4. **共享内存**：Chromium 崩溃最常见的原因是 `/dev/shm` 太小（容器默认 64MB）。compose 已设 `shm_size: 512mb`，并加了 `--disable-dev-shm-usage` 兜底。

5. **浏览器 profile 必须持久化**：登录态存在 profile 目录（`SPARKFLOW_PROFILE_ROOT`，默认 `/app/var/douyin`）。compose 把 `/app/var` 挂成飞牛托管卷，容器重建不用重新扫码。**同一账号的 profile 不允许两个浏览器同时打开**，`account_lock()` 已按账号串行化（调度器、扫码、状态查询并发时会排队，最长等 180 秒）。

6. **数据与路径**：所有路径走环境变量（`SPARKFLOW_CONFIG_FILE` / `SPARKFLOW_STATE_FILE` / `SPARKFLOW_LOG_DIR` / `SPARKFLOW_PROFILE_ROOT` / `SPARKFLOW_QR_DIR`），不硬编码。在飞牛上把这些指向共享目录挂载点，避免容器重建丢数据。

7. **时区**：默认 `TZ=Asia/Shanghai`，调度窗口按 `zoneinfo` 计算。容器与宿主时区不一致时以 `TZ` 为准，务必在 compose 中显式设置。火花按自然日结算，时区错了会漏续或重发。

8. **反向代理鉴权**：Web 控制台在未设 `SPARKFLOW_UI_TOKEN` 时仅允许回环地址。经飞牛反向代理访问时，`request.client.host` 会变成网关地址而返回 401。解决办法：设置 `SPARKFLOW_UI_TOKEN` 走 Bearer，或在代理层注入并信任 `X-Forwarded-For`（当前实现未解析该头，推荐用 Token 方式）。

9. **Windows 文件锁**：SQLite 用 WAL 模式，连接必须显式关闭，否则 Windows 上删除/覆盖 db 报 `PermissionError [WinError 32]`。`StateStore._session()` 已统一处理，新增数据库访问务必走该方法。

## 并发与多副本

- 当前账号锁是**进程内** `RLock`。单个 `scheduler` 容器 + 单次任务调用没问题。
- 若开多个 scheduler 副本，或 web 的手动触发与 scheduler 同时跑，进程内锁失效。此时 `claim()` 的原子占位与 CAS 仍能保证「同一天同一目标只发一次」，但会出现一个 worker 白跑（claim 失败被跳过）。要彻底消除需换成跨进程锁（文件锁 flock / Redis SETNX）。

## 抖音通道的事实约束

这些是实测结论，不是推测，改动前先读：

| 事项 | 事实 |
|---|---|
| 火花在哪 | 个人号一对一私信。入口是 `www.douyin.com` 首页的「消息」浮层（`[data-e2e="im-dialog"]`），**不是** `creator.douyin.com` 的创作者私信后台——后者是创作者↔粉丝的消息管理，和好友火花是两套 |
| 登录判定 | 只认 cookie 里的 `sessionid` / `sessionid_ss` / `sid_tt`。`passport_csrf_token` 未登录时也存在，用它判断会误判成"已登录" |
| 火花读取 | `[class*="streakContainer"]` 里 `img.commonStreakicon` 的 src 含 `gray` = 已熄灭，`normal` = 点亮；`[class*="normalText"]` 的文本是连续天数 |
| 发送通道 | 走 WebSocket + protobuf（`imapi.douyin.com`），**没有 HTTP 发送接口**，所以拿不到"服务端确认"，证据只有气泡回显 |
| 消息列表顺序 | DOM 里是**倒序**，索引 0 是最新一条 |
| 归属判定 | 气泡祖先类名包含 `isFromMe`（形如 `MessageBoxContentisFromMe`），按词边界匹配会失败 |
| 双向限制 | 火花只认双方都有发送行为。程序只能完成"自己这一半"，对方不回，火花照样断；单方连发不会让天数增加 |

## 错误处理要点

| 场景 | 当前行为 | 注意 |
|---|---|---|
| 配置文件缺失/非法 JSON/字段缺失 | `ConfigError` 直接抛出，进程退出 | 启动前先 `python main.py --patrol` 验证配置 |
| account 引用未定义 worker | 配置校验阶段拒绝 | 改 worker 名或启用对应 worker |
| 目标不存在/已禁用 | 巡查报 `target_missing`，调度 `skipped+1` | 不会误发 |
| worker 健康检查失败 | 巡查报 `worker_unhealthy` 并通知 |  unhealthy 不阻止其他账号 |
| worker.send 抛异常 | 捕获并记录 `type(exc).__name__`，落 `failed` | 不会中断整批任务；但异常细节不入状态库，需查日志 |
| 结果不确定（evidence=none） | 落 `needs_verification`，当天不重发 | 这是防重发的最后一道闸 |
| CAS 提交失败（generation 变了） | 放弃写入，记 `skipped` 并告警日志 | 说明有并发接管 |
| 通知 URL 未配置（Webhook/Bark） | 跳过并告警日志 | 密钥、设备 key 都不会打印到日志 |
| Bark 地址非法或非 http(s) | 跳过并告警日志 | base URL 只从 env 读，去除末尾斜杠后拼 `/push` |
| 多个通知通道部分失败 | 任一成功即返回成功 | 失败通道各自记录日志，不影响其他通道 |
| 调度循环异常 | 捕获后继续下一轮 | 避免单个错误让常驻进程退出 |

## 已知限制

- `patrol.offsetMinutesBeforeWindow` 是预留字段，当前每轮调度都跑巡查，未按窗口偏移调度。
- 通知通道实现了 Bark（公共服务/自建服务端）与通用 webhook；Telegram/钉钉/企微需在其侧配置兼容 JSON 的 webhook 入口，或自行扩展 `notifications.py` 的 `_SENDERS`。
- Bark 自建服务端需支持 V2 `/push` 接口（官方 server 与主流自建实现均支持）；只依赖 HTTP 2xx 判定送达，不解析响应体 code。
- Web 控制台不提供在线写配置；配置改完需重建/重启容器（config.json 是只读挂载）。
- worker 是同步阻塞调用；如果要并发发送多个目标，需改造成异步或进程池，并同步把账号锁换成跨进程锁。

## 合规提示

本项目用浏览器自动化代替人工完成"每天给好友发一条消息"这个动作，属于在平台协议之外操作账号，**存在被限流或封号的风险**，请自行评估后使用。

明确不做的部分：验证码识别、设备指纹伪造、请求签名逆向、风控规避。这些既违反平台条款，也会让账号更容易被判定为异常。

工具能做到的边界：完成"你这一半"的发送动作。火花是否续上取决于对方是否也发送，程序无法替代。若用于自己的第二个账号，两个账号都需托管并互相发送才能形成闭环。
