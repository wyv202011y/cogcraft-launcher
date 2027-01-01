# CogCraft 启动器 2.0（Go + Wails v3）重写计划

> 状态：草案（待拍板） · 2027-01-01 · 基线：`master` = 1.2.45（`b730e42`）
> 参考：`docs/ARCHITECTURE.md`（现有 Python 版）、`docs/INTEROP.md`（跨仓库契约）
> 被否方案：GPT 的 2.0.0-beta.2（本地 HTTP + 系统浏览器）——窗口不能交给浏览器

## 一、决策

| 项 | 选择 | 不选的理由 |
|---|---|---|
| 语言 | **Go 1.27.x**（标准库为主） | Rust 见 §1.1 |
| 窗口 | **Wails v3**（v3.2.x，钉死版本）：Windows 内嵌 WebView2、macOS 内嵌 WKWebView —— 应用自己的窗口，没有地址栏、无浏览器标签页、无外置浏览器依赖 | GPT 版的「127.0.0.1 HTTP + 系统浏览器」；pywebview 继续用（Python 运行时问题不解决） |
| 前端 | 现有 `ui/` 原样（无构建链、无 npm），只换桥接层 | 引入 Vite/框架 = 自找构建负担 |
| 发布 | 单文件 exe / .app；Windows 独立 JRE 复用现有 `_install/runtime` 方式 | 不再带 Python、不再 PyInstaller |
| 分支 | **不开分支、直接覆盖**：`master` 上把 Python 后端换成 Go（`git rm app.py engine/*.py` 等），历史靠 `v1.2.45-20261231` tag 回滚 | 用户拍板 2027-01-01：做事做绝，不留双轨 |
| 版本 | 2.0.0；**独立更新源** `latest-2.json`，不写进 1.x 的 `latest.json` | 1.x 自更新会把 2.0 包当自己升级 → 必炸 |

### 1.1 Go vs Rust（极端选项先结掉）

- 这套后端的复杂度全在：HTTP/TLS/并发下载/JSON 绑定/清单 diff/进程管理/字符串处理。Go 的 goroutine、`net/http`、`encoding/json`、`os/exec` 是现成且贴合的；Rust 一样能做（Tauri 2 也是系统 WebView 原生窗口），但要自己扛 async 运行时、生命周期、跨模块共享状态，改写成本约 2~3 倍，出错率更高，换来的只是更小体积和内存安全。
- 启动器的体积大头是 JRE（200MB+），省那 5~10MB 没意义；内存安全价值不如「能尽快把行为搬全并验证」。
- 结论：**Go**。除非你明确说「优先安全加固/愿意多花一倍时间」，才考虑 Rust + Tauri 2。

## 二、架构

```
┌─────────────── cogcraft.exe / CogCraft.app（单二进制）───────────────┐
│  main.go   单实例锁 → Wails app → 窗口(WebView2 / WKWebView)          │
│                                                                       │
│  ui/*.html|js|css  (go:embed)  ← 原样，只换 00-bridge-api 的 realApi   │
│        │  window.pywebview.api.X(...)  → 薄 shim → App.Call(名, JSON)  │
│        ▼                                                              │
│  internal/rpc   62 个方法（名同 1.2.45）+ 事件桥(Events.Emit→__onEvent) │
│        │ 单向依赖                                                       │
│        ▼                                                              │
│  internal/pipeline（DISK→LOADER→LIBRARIES→ASSETS→FILES→DONE）           │
│    ├── internal/dl       统一下载引擎（闸门/分片/host 上限/校验/补轮）    │
│    ├── internal/netx     HTTP/TLS/重试/连接池/站点镜像/LAN 回落          │
│    ├── internal/manifest 拉清单/缓存/变体/plan_sync/旧模组筛查          │
│    └── internal/launch + internal/jvm  参数、options、子进程            │
│                                                                       │
│  internal/auth  internal/device  internal/hw  internal/crash            │
│  internal/update internal/bundle   internal/banstate  internal/store    │
└───────────────────────────────────────────────────────────────────────┘
```

要点（每条都是 1.2.x 踩过的坑，Go 侧必须照做）：

1. **桥**：注入 `window.pywebview.api` 的 Proxy shim（保持 01-core/02-events 零改动）。
   每个调用 → `App.Call(method, argsJSON)` → json 解参、调同名 handler、返回 JSON。
   事件：Go `Events.Emit(kind, data)` → JS 侧转 `window.__onEvent(kind, data)`；
   并保留现有 300ms `poll()` 兜底（不信任界面一定收到推送）。
2. **并发**：Python 线程 → goroutine；取消用 `context.Context`（对应 `_cancel`）。
   现有 job_status / get_update_progress / poll 的语义与字段名照旧。
3. **下载引擎**（`internal/dl`，照 `engine/downloader.py` 1:1 搬）：
   - `AdaptiveLimiter`：16→48，只认 429/503 才砍半，砍半后 10s 冷却期小步 +step/4；吞吐降 **不降档**
   - `split_parts_for(剩余任务)`：预算 32 / 上限 16 / 阈值 1MB；`download_ranges` 每片 ≥256KB
   - 按 host 上限：`cogcraft.top` ≤5（nginx limit_conn perip 8），与全局闸门同层
   - 候选源有序试错（见 §四 验收表）、断点续传、sha1+size 校验、证书被拆且**有 sha1** 才免验证重下、失败补轮、`stats{done,total,bytes,rx,...}`、3 秒瞬时速度
4. **数据目录**：改用用户目录（Windows `%APPDATA%\cogcraft`，macOS `~/Library/Application Support/cogcraft`），
   首次启动做一次性迁移：旧 app 包内 `data/`（`client/`、`client-test/`、`settings.json`、`filecache.json`、`auth.json`、`logs/`）→ 新目录**复制**后记标记；旧目录保留不删，可回滚。
   游戏目录默认值不变，绝不因为迁移移动玩家游戏目录。
5. **自更新**：Windows 无法替换正在运行的 exe → 沿用「下载 zip → 校验 sha256 → 写 bat/sh → 退出 → 脚本替换 → 重启」；
   新通道文件 `latest-2.json`（结构同 `latest.json`，但只给 2.x 看）；1.x 的 `latest.json` 保持指向 1.2.45 直到下线。
6. **发布物**：`cogcraft-<ver>-windows-x64.zip`（含 exe 与 runtime）、`cogcraft-<ver>-macos-arm64.zip/.dmg`；
   CI：GitHub Actions `windows-latest` / `macos-latest` 各跑 `go test -race ./...` → `wails3 build` → sha256 → 更新 `latest-2.json`（复用现有 HK2/25585 发布链路）。

## 三、目录结构（分支 `go-rewrite` 根）

```
go.mod / go.sum          module cogcraft.top/launcher
main.go                  Wails 启动、窗口、托盘、单实例
internal/rpc/            Api service：62 个方法 + 事件桥 + 入参校验
internal/dl/             统一下载引擎（↔ downloader.py）
internal/netx/           HTTP/TLS/重试/重定向/下载 ranges/站点镜像/LAN（↔ net.py）
internal/manifest/       拉清单+缓存+变体+pick_variant/plan_sync（↔ manifest.py）
internal/pipeline/       六步流水线 + ticker/进度（↔ pipeline.py, libraries.py, assets.py）
internal/launch/         参数、servers.dat、options.txt、启动子进程（↔ launch.py）
internal/jvm/ hardware/  调优、硬件探测、Java 跑分（↔ jvm.py, hardware.py, bench.py）
internal/auth/ device/   外置登录、档位、eid 指纹（↔ auth.py, device.py）
internal/crash/          识别/脱敏/HMAC/导出（↔ crash.py）
internal/update/ bundle/ 自更新、资源包导入导出（↔ updater.py, selfupdate.py, bundle.py）
internal/banstate/       封禁状态与清盘（↔ banstate.py, banwipe.py）
internal/store/          设置、缓存、路径、日志（↔ app.py 的设置/路径部分）
ui/                      ← 现有文件原样，只改 00-bridge-api.js 的 realApi 段
assets/ bench/           ← 现有图标、Bench.java 等
testdata/                真清单快照、fixtures（脱敏）
```

## 四、行为验收清单（从 1.2.x 冻结，Go 侧逐条打勾）

| # | 行为 | 出处 | Go 侧怎么验 |
|---|---|---|---|
| 1 | 变体/档位：`full/simple/test-full/test-simple`、`tier` 6h TTL、测试模式自动连 `server_test` 且强制 `test-*` 变体 | app.py `mode/tier/resolve_variant_id/effective_manifest`；ci/test_variant_mode.py, test_test_mode_launch.py, test_tier_auto.py | 单测 + 真清单断言 server=25575 |
| 2 | `plan_sync`：sha1 比对、旧模组筛查、extra/missing mods、config 特判 | engine/manifest.py；ci/test_stale_mods.py | Go 输出与 Python 1.2.45 同一输入下 JSON 逐字段对拍（golden） |
| 3 | 下载引擎全部语义（§二-3） | engine/downloader.py 1.2.45；ci/test_download_engine.py | httptest 本机服务：2MB→8 条 Range、host 上限、503 补轮、sha1 拒收、429 退让不因吞吐降 |
| 4 | 候选源顺序：assets=BMCLAPI2→BMCLAPI→官方；libs=镜像→阿里云→bmclapi；loader 同 | assets.py/libraries.py | 单测（URL 列表） |
| 5 | 证书被拆兜底：仅当有 sha1 才免验证重下；HTTPS 传输安全降级只限这条路径 | downloader.py, tls 回归 | httptest TLS 自签/坏链 fixture |
| 6 | LAN 回落 `192.168.3.40:25585/8899` 探活、站点镜像 | net.py lan_site_url/lan_auth_url；test_lan_fallback.py, test_site_mirror.py | 单测 |
| 7 | options.txt：仅首次准备同步 + 发布时「强制同步」标签才覆盖 | release notes 1.2.x | 单测 |
| 8 | 启动参数：`--quickPlayMultiplayer`（auto_join 才带）、`--username/--uuid/--accessToken` 拼参、内存/JVM 调优、bench 兜底 | launch.py jvm.py；test_yggdrasil_env.py | 与 Python 版同输入的 argv 完全一致（对拍） |
| 9 | 设备指纹 eid 与 `HwidClient.java` 同算法 | device.py + INTEROP §5 | 固定输入金样 + 模组侧对拍 |
| 10 | 外置登录：注册/登录/刷新/档位；注销、QQ 绑定流程 | auth.py；test_auth_transport.py | httptest auth server 夹具 |
| 11 | 封禁：403 清盘、ban 状态条、封禁阻止启动、解封回滚 | banstate.py banwipe.py；test_ban_client.py | 单测 + 状态机表驱动 |
| 12 | 崩溃：识别 classify/suspect mods、脱敏（accessToken/uuid/Bearer/命令行打码）、`COGCRAFT-CRASH-V1` HMAC 签名、外发提示、导出 | crash.py；test_crash_redact.py/sign/export.py | 用 1.2.43 的真实样例金样比对脱敏输出 |
| 13 | 自更新：preflight、zip sha256 校验、替换脚本（bat/sh）、失败回滚、`adopt_legacy_data` | selfupdate.py updater.py；test_selfupdate*.py | 单测 + 真机装一次 |
| 14 | 数据迁移：1.x→2.0 一次性、复制不删、旧版能退回 | app.py userdata/bundle_data_dir | 夹具目录树测试 |
| 15 | 首启向导、全屏首次准备、`finish_onboard`、`dismiss_donate`、主题跟随系统 | ui/js 08/12/13 + app.py | 真机点一遍 |
| 16 | 资源包 list/import/delete/export（bundle） | bundle.py；test_bundle*.py | 单测 + 真机 |
| 17 | 单实例锁、退出收尾（停子进程、落盘）、窗口关闭钩子 | singleinstance.py shutdown.py；test_shutdown.py | 单测 + 真机 |
| 18 | 日志：`launcher.log` 的 `[speed] 并发 → N（…）`、崩溃编号可查 | pipeline.py, app.py | 跑一遍装包 grep |

> 全部 46 个 `ci/test_*.py` 里真正测行为的部分都进上表；纯源码文本断言（如 `"xxx" in psrc`）不搬，改成 Go 行为测试。

## 五、阶段计划

| 阶段 | 内容 | 出口标准 |
|---|---|---|
| **P0 契约冻结**（0.5 天） | 冻结 1.2.45；从现有代码抽上表清单；做 fixtures：真清单快照（脱敏）、Python `plan_sync` 金样 JSON、崩溃样例、argv 金样 | 清单每行都有出处；金样可复现 |
| **P1 骨架**（1 天） | go.mod / Wails v3 窗口（WebView2+WKWebView）/ `go:embed` ui / 桥 shim + Events / 单实例 / 日志 | 双平台能开窗口、显示现 UI、桥能调通 `bootstrap` 和 `poll`（假数据） |
| **P2 网络+下载引擎**（2 天） | `netx` + `dl` 全量语义；httptest 套件 | `go test -race ./internal/dl` 覆盖 §二-3 全部条目，含 429/分片/host 上限/证书兜底 |
| **P3 清单+流水线+启动**（2 天） | `manifest`（含 plan_sync golden 对拍）、`pipeline` 六步、`launch`、`jvm`、`hw`、`bench` | 用真清单对拍 diff=0；装上 1.21.1+NeoForge 21.1.268 并启动进主服 |
| **P4 账号/客户端侧功能**（2 天） | auth/tier/变体/测试模式/QQ 绑定/封禁/资源包/崩溃（脱敏+HMAC）/设备指纹 | 上表 1,6-12,16 项全过，单测+夹具 |
| **P5 自更新+打包+发布链**（1.5 天） | `update`、迁移、Windows/macOS 打包、CI 双平台、`latest-2.json` 写入 | tag 出来 → CI 出双平台包 → HK2 验证脚本拉包比对 sha256 |
| **P6 真机验收+灰度**（2 天） | Win11（含 1.2.45 升级路径）与 macOS 走完：首次准备→进主服→进测试服→再次启动→断网重试→切换变体→导入导出→崩溃导出→自更新 | 验收表全过；beta/admin 先切 `latest-2.json`，观察到稳定再给全体 |

合计约 11 人天（AI 陪跑抓得紧会更短）；荐按阶段提交，每阶段一个 PR/合并点。

## 六、风险与待拍板

**风险**
- Wails v3 2026-10 才 1.0（当前 3.2.x），版本要钉死；v3 要求 Go ≥1.26（本机 Go 1.27 可用，容器里装）。
- WebView2 Runtime：Win10 少数机器没有 → 只能给「安装 WebView2 Runtime」链接，**不回退浏览器**。
- macOS 打包/签名：未签名会触发 Gatekeeper（现状 1.x 也一样）；如要签名另说。
- Go 的证书链行为与 Python/系统信任库不同，证书被拆场景要专门测（§四-5）。
- Wails 的 `Events.Emit` → JS 时机和 pywebview 的 `evaluate_js` 不一样；保留 300ms `poll` 兜底当保险。
- 2.0 换数据目录后，1.x 与 2.0 不能同时用同一份数据（文档要求先退出旧版）。

**已拍板（2027-01-01）**
- 不开分支，master 直接覆盖；完成后打 `v2.0.0`；1.2.45 只存在于 tag 里当回滚点。
- 重写期 master 不做发布（不打 1.x tag）；CI 改造成 Go 后恢复。
- 次轮追加的三条硬要求见 §七/§八/§九（日志轮转、HK2 自动回报、绝不让串行任务拖死进程）。


## 七、日志系统（从第一天就按这个做）

目标：可查、可轮转、可脱敏、不阻塞。

- 包：`internal/logging`。全局一个 `Logger`：
  `logging.Infof(tag, format, args...)` / `Warnf` / `Errorf` / `Debugf`；每条带时间戳（毫秒）、级别、tag。
- **异步 + 有界队列**：日志进 `chan entry`（容量 4096），后台单 goroutine 写文件；队列满 → 丢弃并计数，
  下次写出时补一行 `[log] 队列满，已丢弃 N 条`。**任何日志调用都不等待磁盘**。
  退出时 `logging.Close(2*time.Second)` 带超时 flush。
- **轮转**：`logs/launcher.log` 超过 5MB → 关闭 → 改名 `launcher-20270102-101500.log` → 重开；
  启动时也查一次。保留最近 10 个。**轮转失败（Windows 文件被占）不得让写入失败**：降级为继续写当前文件 + 打一条警告。
- **敏感值打码在写盘前**：`accessToken`、`--accessToken X`、`authorization: Bearer`、`uuid`、
  `--uuid`（保留 `--username`，排障要）、`session=`。
  与崩溃导出共用同一套 `internal/redact`（正则表单点维护）。
- 文件：`logs/launcher.log`（主）；`logs/crash-*.txt` 维持现有格式；`logs/reports/`（见 §八）。
- 导出/报告里的日志片段是**截尾**取（最后 256KB）+ 脱敏后再发。

## 八、自动回报（HK2 收集端）

目标：启动器自己出事（启动失败、安装失败、游戏异常退出、panic）后，**自动**把脱敏后的现场交给 HK2，管理端能查。

- 客户端 `internal/report`：`report.Submit(kind, detail)` 只做两件事：组装 JSON → 落盘队列入队（`logs/reports/queue/<id>.json`，含 gzip 压缩后的 log 尾巴 256KB、事件环形缓冲区最近 200 条、版本/系统/模式信息），然后唤醒后台发送协程，**立即返回**。
- 发送：后台协程按 FIFO 发 `POST https://www.cogcraft.top/api/report`（失败可走 `site_mirrors` 吉林候选），
  指数退避（30s/2m/10m/1h…），最多重试 24h 后丢弃；成功删队列文件。
  单条 ≤2MB；同时最多 1 条在飞。断网时静默失败不弹窗。
- 脱敏：先把 `internal/redact` 全量过一遍 → 日志片段交 `crash.Sanitize` → 报告带 `schema` 版本号。
  绝不发 token/password/完整启动命令行（只发打码版）。
- 服务端（HK2）：nginx 加 `location /api/report { limit_req; client_max_body_size 3m; proxy_pass http://127.0.0.1:8897; }`；
  HK2 上跑一个只写不读的小服务（FastAPI/uvicorn 或 nginx+lua 都行，优先简单：Python FastAPI 托管成 systemd），
  校验字段/大小 → 落 `/www/reports/YYYYMMDD/<id>.json.gz` → 返回 `{ok:true,id}`；按 IP 限流。
  查看用命令行/简易列表接口都推迟到后面，先保证落地。
- 触发点：未捕获 panic（`recover` 包装 goroutine 启动器）、安装步骤失败、`launch` 非零退出且崩溃检测命中、
  用户手动「反馈/导出」。所有上报都带 `id`，UI 只显示「错误编号 xxxxx」供对照。

## 九、绝不让串行任务把进程拖死（架构铁律）

1. **UI 线程只做窗口消息**：Wails RPC handler 只解析参数 → 启动 goroutine/入队 → 立刻返回；耗时操作一律 `context` 化。
   需要进度的返回 job id，靠事件 + `poll()` 兜底，不靠同步等待。
2. **任何阻塞调用必须有 deadline**：网络每跳用 `idleTimer`（每次读到数据重置，超时取消请求）；
   文件/子进程用带超时的 ctx；`exec.CommandContext` 禁止裸 `exec.Command(...).Run()`。
3. **事件推送不阻塞生产者**：事件总线是有界队列（容量 1024），满了丢最旧并记日志；UI 的 300ms `poll` 是最终保险。
4. **日志异步**（§七），队列满丢日志不丢请求。
5. **锁内不做 I/O / 网络**；共享状态只留短临界区。
6. **退出限时**：关闭窗口 → 取消所有 ctx → 最多等 3s（子进程/落盘）→ 直接退。
7. **静态守卫**：`internal/archtest` 的 Go 测试扫描源码，出现以下即失败：
   `time.Sleep(`（只有 `internal/x/sleep.go` 里的 `SleepCtx` 允许）、`http.Get( / http.Post( / http.DefaultClient`、
   裸 `exec.Command(`、`log.Print`（必须走 `internal/logging`）、`os.ReadFile` 之外的同步 `io.ReadAll(resp.Body)`（日志包除外）。
   新代码要绕开，必须显式在豁免表里写原因。
