# 飞牛 fpk 打包与安装

本项目按飞牛官方 **Docker 类型 fpk** 交付，结构与 `fnpack create --template docker` 生成的一致。飞牛不现场构建镜像，必须先构建并推送镜像，再把镜像地址注入 compose 打包。

## 目录

```
fpk/
├── manifest                 # 应用元信息（version 由构建脚本注入）
├── config/
│   ├── privilege            # run-as=package，最小权限
│   └── resource             # docker-project + data-share
├── cmd/                     # 9 个生命周期脚本，main 处理 start/stop/status
├── wizard/                  # 安装向导
├── app/
│   ├── docker/docker-compose.yaml   # image: maglcal/sparkkeeper:v0.1.0（真实引用）
│   ├── ui/config                     # 桌面入口，port 取 ${wizard_port}
│   └── ui/images/                    # 图标（scripts/make_icons.py 生成）
├── ICON.PNG / ICON_256.PNG
```

## 关键设计

- **单容器**：`serve_all.sh` 同时起调度器（`cron_runner.py --loop`）和 Web（`main.py --web`），appcenter 按 compose 拉起，`cmd/main` 的 status 检测容器 `sparkkeeper` 的运行态。
- **配置持久化**：首次启动把 `config.example.json` 复制到 `/app/etc/config.json`（挂载到飞牛 data-share 的 `sparkkeeper/etc`），之后用户修改不被覆盖。
- **数据持久化**：状态库与日志写到 `/app/var`（挂载到 `sparkkeeper/data`），升级不丢。
- **密钥**：Bark / Webhook / UI Token 全部从环境变量读取，compose 从宿主环境透传；不写进 config.json，不进镜像。
- **架构**：manifest 声明 `platform=x86`，与飞牛当前仅支持 x86_64 第三方应用一致。

## 已发布镜像

| 标签 | Digest | 说明 |
|---|---|---|
| `maglcal/sparkkeeper:v0.1.0` | `sha256:060f9e27ecd990b4aadb87ed317d162c065b28865046feb8eb7cdd5f442f8d3a` | 正式版本 |
| `maglcal/sparkkeeper:latest` | 同上 | 跟随最新 |

仓库为**公开**（`is_private=false`），飞牛设备可直接匿名拉取。镜像约 50MB（压缩后），拆分了依赖层。

打包时镜像引用已写死在 compose 里，直接构建即可：

```bash
./scripts/build-fpk.sh              # 签名打包（默认 SIGN=1）
SIGN=0 ./scripts/build-fpk.sh       # 无签名调试包，不可上架
```

## 构建步骤

### 1. 构建并推送镜像

飞牛不现场 build，镜像必须在可达的仓库里。用自带脚本构建 + 推送（在装有 Docker 的主机，如 CT108）：

```bash
docker login                      # 先登录 Docker Hub
NAMESPACE=你的dockerhub用户名 VERSION=0.1.0 ./scripts/publish-image.sh
```

脚本会构建 `linux/amd64` 镜像，打 `v0.1.0` 与 `latest` 两个 tag 并推送。只构建不推送用 `PUSH=0`。

等价的原始命令：

```bash
docker build --platform linux/amd64 -t 用户名/sparkkeeper:v0.1.0 .
docker push 用户名/sparkkeeper:v0.1.0
```

⚠️ **镜像必须公开**：飞牛设备拉取镜像时不做登录，私有仓库会拉取失败报 `unauthorized`。若确实要用私有仓库，需要在飞牛侧配置仓库凭据，本项目未内置该流程。

镜像 tag 必须与注入 compose 的完全一致，否则安装时报 `manifest unknown`。

#### 国内网络的两个坑（已实测）

`registry-1.docker.io` 若被 DNS 污染/代理错误路由（表现：`x509: certificate is valid for *.facebook.com ... not registry-1.docker.io`），会同时卡住构建和推送：

1. **拉基础镜像**：从国内镜像源拉再本地打标，绕开 `docker.io`。
   ```bash
   docker pull docker.m.daocloud.io/library/python:3.11-slim
   docker tag  docker.m.daocloud.io/library/python:3.11-slim python:3.11-slim
   ```
2. **推送**：`docker push` 常卡在最后一层或 manifest（层能传、manifest PUT 挂死）。用 `crane` 走代理推送可稳定完成，且会自动跳过已存在的层：
   ```bash
   curl -sSL -x http://<代理>:7890 -o crane.tar.gz \
     https://github.com/google/go-containerregistry/releases/latest/download/go-containerregistry_Linux_x86_64.tar.gz
   tar xzf crane.tar.gz crane && chmod +x crane
   docker save maglcal/sparkkeeper:v0.1.0 -o sf.tar
   HTTPS_PROXY=http://<代理>:7890 ./crane push sf.tar maglcal/sparkkeeper:v0.1.0
   HTTPS_PROXY=http://<代理>:7890 ./crane push sf.tar maglcal/sparkkeeper:latest
   ```

另：`uvicorn[standard]` 会拉 uvloop/httptools/watchfiles 等编译扩展，单层 40MB+ 难以推送；本项目已改为纯 `uvicorn`，并把依赖拆成多个小层（最大 11MB）。

### 2. 在 Linux / 飞牛设备上打包

Windows 版 fnpack 1.3.3 打包已知失败（`sync ... Access is denied`），签名打包务必在 Linux 或飞牛 NAS 上做。

> **签名不绑机器，绑的是私钥。** 签名是拿 `developer.key` 对包内容做 `sha256WithRSAEncryption`，验签用 `developer.crt` 的公钥，和在哪台电脑上执行无关。证书扩展里只有 KeyUsage / EKU=CodeSigning / CA:FALSE / dev_id / email / purpose，**没有任何设备绑定字段**。

#### 证书身份从哪来（2026-12-03 实测确认）

提交给飞牛 CA 的 CSR 只有通用主体：

```
CN=fnOS Development, O=fnOS, OU=P1
```

`dev_id`、邮箱、`(证书编号)` 这些**都是 CA 签发时按你的开发者账号注入的，不在 CSR 里**。所以：

- 换机器 / 重新生成密钥对**不会**变成"另一个身份"，只要仍用同一账号提交，签回来还是 `dev_e08595eb50`。
- 反过来，证书必须与**签名时用的私钥**配对，公钥不匹配的证书装上去也签不出有效包。

核对方法（两边都取 DER 再哈希，不能一边 PEM 一边 DER）：

```bash
openssl x509 -in developer.crt -noout -pubkey | openssl pkey -pubin -outform der | openssl dgst -sha256
openssl rsa  -in developer.key -pubout -outform der | openssl dgst -sha256
```

两条输出必须完全一致。也可以用证书里的 `Subject Key Identifier` 前 20 字节快速核对。

#### 当前证书（2026-12-03 签发）

| 项 | 值 |
|---|---|
| Subject | `CN=fnOS Development: dev_e08595eb50 (4735263002), O=fnOS, OU=P1` |
| 有效期 | 2026-12-03 → 2027-12-03 |
| SHA256 指纹 | `03:8F:3E:32:F6:FC:A2:AA:9F:D8:8B:98:F7:60:18:A4:B1:78:3A:50:CC:E1:3C:93:95:EA:E9:38:FE:B5:7A:01` |
| 私钥位置 | 仅 CT108：`~/.fnos-cert/developer.key`（权限 600），导入副本 `~/.config/fnpack/certificates/` |

> 旧证书（`0E:C2:…:EA:1A`，2026-12-02 签发）已注销，勿再使用。

安装新证书到 fnpack 证书库（会先校验公私钥配对，不匹配直接拒绝，并备份旧证书）：

```bash
~/fnos-cert/install-cert.sh /path/to/developer.crt
~/fnpack cert status          # 核对指纹 03:8F:3E:… 与有效期
```

`fnpack cert` 只有 `status` 和 `import`，**不提供生成密钥或签发功能**；CSR 必须本地 openssl 生成后到开发者后台提交。

#### 打包

```bash
# 正式上架包（需先导入开发者证书）
SIGN=1 ./scripts/build-fpk.sh

# 本地调试包（不能上架）
SIGN=0 ./scripts/build-fpk.sh
```

产物为 `fpk/sparkkeeper.fpk`，脚本结束会打印大小、SHA256 和包内签名证书的主体/指纹。

#### 签名结构与你需要知道的边界

包内 `META-INF/` 下有 `checksums.json`（逐文件 sha256）、`developer.crt`、`signature.json`：

```json
{"version":1,"algorithm":"RSA-SHA256","certificate_sha256":"038f3e32…","signature":"<base64 256 字节>"}
```

`certificate_sha256` 与开发者证书指纹一致，说明包确实是用新证书签的。**但签名覆盖的具体字节序列是 fnpack 内部实现（`trimpkg/signature.calculateChecksums`），没有公开规范**，我按 checksums.json 原文 / 规范化 JSON / 拼接摘要等多种形式都无法在本地用 openssl 复现验签成功。因此：

- 本地能确认的是：打包过程成功、证书已嵌入且指纹正确、签名块结构完整。
- **能否通过验签的最终判据只有飞牛 App Center 的安装/审核**，不要仅凭本地 openssl 结果下结论。

#### 图标

`scripts/make_icons.py` 生成 64/256 两档 PNG（深靛渐变圆角底 + 白色循环箭头）。fnpack 模板自带的是飞牛官方品牌图标，**不能直接用作第三方应用图标**，会被判误导。

### 3. 安装

飞牛桌面 → 应用中心 → 右上角设置 → 手动安装应用 → 选 `.fpk`。安装后在桌面打开「火花管家」，配置 Bark/Webhook 通知：

1. 进入应用详情 → 环境变量，设置 `SPARKFLOW_BARK_BASE_URL`、`SPARKFLOW_BARK_DEVICE_KEY` 等。
2. 编辑挂载目录里的 `config.json`（`sparkkeeper/etc/config.json`），启用需要的通知通道。
3. 重启应用。

## 限制与坑

- **ARM 不支持**：`platform=x86`，飞牛 ARM 机型当前无法安装第三方应用。
- **镜像 tag 一致性**：compose 里的 tag 必须与已推送的 tag 完全一致（当前 `maglcal/sparkkeeper:v0.1.0`），否则安装报 `manifest unknown`。换版本要同时改 compose 与 manifest，并重推镜像。
- **无签名包不可上架**：`SIGN=0` 只用于本地验证；`SIGN=1` 需要 fnpack 证书库里有有效证书（当前 2026-12-03 → 2027-12-03）。
- **端口可配**：manifest 写 `service_port=${wizard_port}`（需 fnOS 1.2.1200+，故 `os_min_version=1.2.1200`），安装向导的 `wizard_port` 决定端口；compose 用 `${TRIM_SERVICE_PORT:-8787}:8787` 映射，UI config 的 port 也用 `${wizard_port}`。三处必须指向同一个变量，只改一处会导致装不上、容器起来但打不开、或桌面图标跳错端口。容器内部始终监听 8787，不受用户选择影响。
- **Bark 服务端**：只支持 V2 `/push` 接口；老版本服务端需升级。
- **验签只能由飞牛判定**：签名载荷格式未公开，本地无法独立复现验签。

## 本次构建记录（2026-12-03）

| 项 | 值 |
|---|---|
| 产物 | `dist/sparkkeeper_0.1.0_x86.fpk`（137KB，2026-12-03 改名「火花管家」+ 液体玻璃图标后重新打包） |
| SHA256 | `a2bb34df2fded6bc4e0fcda20b8bdfe599e023a0c169399961088972daaf65f5` |
| 包内证书指纹 | `03:8F:3E:…:7A:01`（dev_e08595eb50） |
| 打包机 | CT108（10.0.0.9，Ubuntu，fnpack 1.3.3 linux-amd64） |
| 镜像 | `maglcal/sparkkeeper:v0.1.0`（公开，digest 与旧名 `maglcal/sparkflow-nas` 相同） |
| 应用标识 | `sparkkeeper`，显示名「火花管家」，安装路径 `/var/apps/sparkkeeper` |
