# 架构说明

## 设计目标

保留参考项目「调度编排与平台实现解耦、状态可核验、并发可控」的组织方式，但把平台相关的自动化实现整体抽离为可插拔 worker。骨架本身不感知任何具体平台。

## 分层

| 层 | 模块 | 职责 | 对应上游 |
|---|---|---|---|
| 入口 | `main.py` | CLI 开关，复用 `--doTask`/`--patrol`/`--web` 风格 | `main.py` |
| 配置 | `core/config.py` | JSON 加载、结构校验、密钥只从 env 读 | `utils/config.py` |
| 模型 | `core/models.py` | Account/Target/SendResult/PatrolReport | 散落各模块 |
| 状态 | `core/state.py` | SQLite 幂等、generation CAS、证据与尝试次数 | `core/streak_state.py` |
| 并发 | `core/locks.py` | 账号互斥 | `core/login_lock.py` 等 |
| 判定 | `core/evidence.py` | 证据分级 → 状态判定 | `core/im_receipt.py` |
| 调度 | `core/scheduler.py` | 窗口、抖动、claim→send→finish | `core/tasks.py` |
| 巡查 | `core/patrol.py` | 只读预检 | `core/patrol.py` |
| 通知 | `core/notifications.py` | Bark（V2 /push）+ 通用 webhook，多通道并行 | `core/notifications.py` / `utils/notify.py` |
| worker | `core/workers/` | 发送端抽象与实现 | `core/protocol_sender.mjs` 等平台实现 |
| 控制台 | `webui/` | FastAPI + 原生 JS | `webui/` |
| 工具 | `utils/` | 日志、时区 | `utils/` |
| 脚本 | `scripts/` | 定时与一次性入口 | `scripts/` |

## 一次调度的数据流

```
cron_runner / --doTask
   └─ Scheduler.run()
        ├─ in_dispatch_window()        窗口判断（支持跨零点）
        ├─ run_patrol()                只读巡查 → 有问题则通知
        └─ for account in accounts:
             └─ AccountLocks.acquire() 账号互斥
                  └─ for target in shuffled targets:
                       ├─ store.claim()        幂等占位 + attempts 上限
                       ├─ worker.send()        可插拔发送（异常被隔离）
                       ├─ evidence.decide()   证据 → sent/needs_verification/failed
                       ├─ store.finish()      CAS 提交，generation 不符则放弃
                       └─ sleep(jitter)       间隔抖动
             └─ notify(task.failed)     失败汇总
```

## 状态机

```
(new) ──claim──> in_flight ──finish(ok,evidence>=receipt_only)──> sent (终态)
                    │
                    ├──finish(ok,evidence=none)──> needs_verification (当天终态)
                    ├──finish(!ok)──> failed (可重试至 attempts 上限)
                    └──异常──> release() → failed
```

`sent` 和 `needs_verification` 都是当天终态，不自动重发。这是「宁可不发，也不重发」原则的落点。

## 并发与一致性

- 单进程：账号锁用 `threading.RLock`，保证同一账号不会被两条并发任务同时处理。
- 幂等：数据库主键 `(account_id, target_id, day)` + `claim()` 原子占位，杜绝同一天重复发送。
- CAS：`finish()` 带 `generation` 条件，若状态已被其他 worker 接管则放弃写入，避免覆盖。
- 多进程/多副本：见 `compatibility.md`，需把账号锁换成跨进程锁。
