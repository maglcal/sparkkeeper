# sparkkeeper 原生化（非 Docker fpk）可行性研究

日期：2026-12-05
背景：Docker 类型 fpk 已全功能落地（0.2.0-16），飞牛实机验证通过。本报告评估改造为飞牛原生（非 docker-project）应用的可行性。

## 一、先纠正一个前提：「原生应用」不是带运行时的框架

查证 developer.fnnas.com 官方文档（应用框架 / 应用资源 / 应用权限 / 环境变量 / fnpack）后的关键事实：

- 原生应用 = 把文件解压到 `/var/apps/{appname}/target`，由 `cmd/main` 脚本负责 start/stop/status。**官方不提供任何内置运行时**（没有 Python、Node、Chromium 之类的平台承诺）。
- 官方模板里「普通应用」只是个空壳：manifest + cmd + config + UI 资源，业务逻辑全靠应用自带。
- 所以「原生化」的真实含义是：**把 Docker 镜像里的整套运行时（Python + Playwright + Chromium + Xvfb + 字体 + 系统库）改成随 fpk 包自带**。Docker 版里镜像解决的事，原生版全要自己解决。

## 二、逐项评估

| 依赖项 | 原生可行路径 | 风险 |
| --- | --- | --- |
| Python 运行时 | 打包 python-build-standalone（约 50MB）或完整 venv | 低。需按 fnOS 的 Debian 基线构建，glibc 版本要留余量 |
| Playwright + Chromium | Chromium 二进制约 350MB，另需 libnss3/libatk 等 40 余个系统库，需从 Debian 容器抽 deb 包随包携带 + LD_LIBRARY_PATH | 高。fnOS 版本更新对系统库无 ABI 承诺，每次系统升级都可能断 |
| Xvfb | 需自带 Xorg server 二进制 + 库；非 root 下依赖 `/tmp/.X11-unix` 存在且权限 1777（dev 期已踩过 `euid != 0` 坑） | 中高。环境假设多，用户机器不可控 |
| 内存/资源限制 | **无等价物**。包用户没有权限自建 systemd scope/cgroup | **硬伤**。见下文 |
| 安装期 apt 装依赖 | 可用 root 生命周期脚本执行，但：安装依赖网络、离线必挂、审核大概率不通过 | 高，且违背最小权限规范（项目 MEMORY 有硬规则） |

## 三、收益核算（这是不推荐的根本原因）

拿原生化的预期收益逐条对账：

1. **省分发体积** → 省不了。ACR 镜像约 600MB 的构成就是 Chromium + Playwright + 依赖层；原生 fpk 自带同一套东西，包体同样是 500MB 级。真痛点是「改一行代码重传 500MB」，正确解法是已列入待办的 `sparkkeeper-base` 基础镜像拆分（业务层只 COPY app，每次发版推 1~2MB），不是原生化。
2. **省内存** → 省不了。4G 机器的内存大头是 Chromium（峰值约 1GB，已从 1616MB 优化到 1071MB），Python 两个进程才 130MB 左右，Docker 本身开销可忽略。原生去掉的只是容器隔离层，Chromium 一字节都不会少。
3. **宿主机保护** → 反而倒退。0.2.0-10 的 `mem_limit 1536m / cpus 2 / pids_limit 300` 是实测救过 4G 宿主机的关键护栏（浏览器顶到上限但 OOMKilled=false，宿主机不被拖死）。原生应用没有等价机制，等于把「浏览器峰值 1GB+」直接暴露给宿主机——用户的飞牛卡死问题会更严重而不是更轻。
4. **用户感知** → 零。fpk 装出来都是应用中心里的一个图标，普通用户感知不到底下是容器还是进程。上架审核层面 Docker 类型是一等公民（官方模板 `--template docker`），没有任何证据表明原生类型有审核加分（此条为推测，无官方依据）。
5. **进程管理** → 略好，可忽略。原生用 cmd/main + status 退出码，比「容器 restart 拉起 + 双进程看护」语义干净一点，但 0.2.0-8 已把看护修到实战可用。

## 四、结论

**可行，但性价比为负，不建议做。**

- 收益侧：五项对账全部落空或倒退，最核心的宿主机保护是纯倒退。
- 成本侧：构建链从「Docker build + fnpack」膨胀为「Debian 容器抽运行时 + 40 余个 deb 依赖打包 + glibc 兼容矩阵」，每个 fnOS 版本都要回归；工程量估 3~5 个开发日，且从此每次发版都要维护两套环境假设。
- 真正该做的是两个已有待办：① 拆 `sparkkeeper-base` 基础镜像解决分发体积；② 4G 机型引导文案（UI 里提示关掉其他吃内存服务）。

## 五、如果将来真要做（留档路线，不启动）

1. 在 Debian 12 容器内构建 portable bundle：python-build-standalone + `playwright install chromium` + Xvfb + 全量依赖 deb 解包到 `app/runtime/`。
2. fpk 用普通模板（非 docker-project），`config/resource` 只留 UI + data-share，`privilege` 保持 `run-as=package`（绝不申请 root）。
3. `cmd/main` start：设 `LD_LIBRARY_PATH` 指向自带库 → 起 Xvfb（`:99`，锁目录放 `$TRIM_PKGTMP`）→ 起 cron_runner + web，写入 `TRIM_PKGVAR`。
4. status 检查心跳文件（复用现有 `scheduler-heartbeat.json` 机制）。
5. 风险验收线：在 4G 真机上确认无 cgroup 护栏时不触发宿主机冻结，否则直接放弃该路线。

## 附：信息来源

- 官方文档：developer.fnnas.com/docs/{core-concepts/framework, core-concepts/resource, core-concepts/privilege, core-concepts/environment-variables, cli/fnpack, guide}（2026-12-05 抓取）。
- 项目实测数据：0.2.0 系列日志（CT108 4G 内存峰值、容器限额实测、镜像构成），见 `.workbuddy/memory/2026-12-03.md`、`2026-12-04.md`。
