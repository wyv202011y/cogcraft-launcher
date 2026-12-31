# 互联说明 —— 这 5 个仓库怎么连在一起

> 写给新加入的人：**先把这一页读完，再看各仓库的 `ARCHITECTURE.md`**。
> 本文件在 5 个仓库各有一份（内容相同），最后核对：2026-12-20（按当时代码逐项核实）。
> 图中所有地址/端口都来自代码与线上配置，不是凭记忆写的。

## 0. 一句话版

```
玩家 ── 启动器(launcher) ──► 官网 HK2：清单 + 文件 + 认证反代
                                │
                                ├─► 家里 192.168.3.40:8898 = modadmin（模组库后台 + 外置认证服）
                                │        ├─ MySQL nlogin（账号 / token / 封禁 / 设备 / 档位）
                                │        ├─ TCP 25567 / 25568 ──► 服务端管理模组（封禁联动）
                                │        └─ 官网后台 PHP ──AES-GCM──► /api/rpc（模组库、清单发布、账号管理）
                                │
                                └─► GitHub Release（启动器本体包，走加速代理）
```

## 1. 仓库一览

| 仓库 | 本地路径 | 是什么 | 技术栈 | 主远端 |
|---|---|---|---|---|
| `cogcraft-launcher` | `个人文件夹/王樱博/启动器/` | 玩家客户端启动器（**不含**模组本体，只拼装） | Python + pywebview + PyInstaller | Gitee `cogcraft/cogcraft-launcher`（`origin`）+ GitHub `wyv202011y/cogcraft-launcher`（`github`） |
| `cogcraft-modadmin` | `项目/modadmin/` | 模组库后台 + **外置认证服（Yggdrasil）** + 封禁联动 | FastAPI + SQLite（+ MySQL 读账号库） | Gitee `cogcraft/cogcraft-modadmin` + GitHub 同名 |
| `cogcraft-site` | `项目/www.cogcraft.top/` | 官网 + 后台（工单/公告/模组管理/账号管理） | PHP 8.2，跑在 HK2 | Gitee `cogcraft/cogcraft-site` + GitHub `wyv202011y/cogcraft-site` |
| `cogcraft-management` | `项目/cogcraft_management/` | 服务端管理模组（原 anti_alt_account） | Java 21 / NeoForge 21.1.x / MC 1.21.1 | Gitee `cogcraft/cogcraft-management` + GitHub `wyv202011y/cogcraft-management` |
| `cogcraft-gungame` | `项目/cogcraft_gungame/` | 枪战玩法模组（服务端） | Java 21 / NeoForge | Gitee `cogcraft/cogcraft-gungame`（只有 Gitee） |

> 还有两个**不在 5 仓里**的目录：`项目/整合包项目/`（客户端整合包构建脚本/产物，无 git）、
> `项目/auth-server/`（合流前的原始认证工程，**非生产**，仅归档参考；生产认证服已在 modadmin 里）。

## 2. 两台机器

| 主机 | 地址 | 跑什么 |
|---|---|---|
| HK2（云） | `103.231.58.92` | 官网 `www.cogcraft.top`（nginx 443）；`/client/` 静态分发（清单、客户端文件、`/client/launcher/latest.json`）；`/auth/` 反向代理到家里 8898（回源走 TLS，pin 自签 CA） |
| 家里主机 | `192.168.3.40`（i7-12700K） | MC 主服 `:25565`、测试服 `:25575`；`modadmin` 服务 `:8898`（TLS，systemd `modadmin.service`）；局域网 nginx 静态站 `:25585`；nginx stream `:8899`（明文收 → 机内 TLS 转 8898）；管理模组外周 API `:25567`（主服）/ `:25568`（测试服）；MCSM 面板 |

## 3. 五条主链路

### 3.1 清单与客户端文件（启动器 ⇄ HK2）

- 启动器 `app.py::MANIFEST_URL = https://www.cogcraft.top/client/manifest.json`，`engine/manifest.py::fetch()` 拉取（带本地缓存 + 失败自动走内网 `http://192.168.3.40:25585/...`，见 `engine/net.py::lan_site_url`）。
- 清单**不是**启动器仓库生成的，也**不在**官网仓库里：它由 `modadmin` 的 `sync.build()` 从 `modlib.sqlite` 计算出来，经官网后台 `modadmin_api.php` 的 `publish` 动作写到 HK2 的 `/www/wwwroot/www.cogcraft.top/client/manifest.json`。
- 清单结构（顶层键）：`schema / client_id / client_name / channel / updated / notice / minecraft / modloader / server / server_test / jvm / auth / links / variants / mods_meta`。
- `variants[]` 当前 4 个：`full`（137 模组，公开）、`simple`（119，公开）、`test-full` / `test-simple`（`access=beta`，对齐测试服版本，`file_base` 指向 `full`/`simple`）。
- 每个文件条目 `{path, sha1, size, source, url}`：`mods/` 走 Modrinth / CurseForge CDN / FTB maven；**配置类只下发 10 条受管文件**（`options.txt`、`servers.dat`、`config/DistantHorizons.toml`、`config/iris.properties`、`config/create-client.toml`、`config/sodium-extra-options.json`、`config/fps_optimizer-common.toml` + 3 个 shaderpacks），其余配置由模组自行生成。自托管文件在 HK2 `/client/files/{variant}/`。
- 可选标记 `"first_only": true`（**仅首次同步**，目前只有 `options.txt`）：启动器 `plan_sync()` 见到它且本地已有这份文件 → 直接算就绪，**不校验 sha1、不进待下载、不覆盖**（玩家在游戏里改的设置不会被冲回出厂值）；本地缺文件（首次准备 / 被删）照常下发。要强制刷一遍：后台发布时勾「强制同步」→ 那份清单不给它带 `first_only` → 走正常 sha1 对比覆盖一次，下次不勾自动恢复仅首次。规则在 `ci/test_first_only.py`。
- `delete[]`：切版本/换变体时要清掉的旧文件（只含模组与旧 shaderpacks，**不含**被裁掉的配置）。
- 启动器侧消费：`engine/manifest.py::pick_variant(mf, vid, tier)`（**必须带 tier**，否则 `access=beta` 的变体被滤掉回退 `full`，1.2.14 修过）、`plan_sync()`、`extra_mods()`；`engine/pipeline.py::Pipeline(tier=)` 六步安装（DISK→LOADER→LIBRARIES→ASSETS→FILES→DONE）。

### 3.2 账号 / 登录 / 档位（启动器 ⇄ modadmin 的 `/auth`）

- 启动器 `engine/auth.py`：`api_base(manifest)` 取清单 `auth.api`（线上 `https://www.cogcraft.top/auth`），内网兜底 `http://192.168.3.40:8899/auth`。
- 端点（modadmin 内 `app.mount("/auth", authserver)`）：
  - `POST /register`、`GET /exists`、`POST /authenticate`、`POST /refresh`、`POST /validate`、`POST /invalidate`、`POST /signout`
  - `/sessionserver/session/minecraft/join`、`/hasJoined`、`/profile/{uuid}`、`/api/profiles/minecraft`、`/api/user/profile/{uuid}`
  - `GET /client/tier`（启动器 `refresh_tier()` 每 6 小时问一次 → `normal/beta/admin`）
  - `/bind/code`、`/bind/status`、`DELETE /bind`（QQ 绑定，走内网 LLOneBot）
  - `GET /`（Yggdrasil 元信息 + RSA 公钥）、`GET /healthz`
- 账号库是**现有 MySQL `nlogin` 表**（主服权威），密码 BCrypt；新增表 `yggdrasil_token / yggdrasil_join / qq_binding / bind_code / client_tier / account_ban / cogcraft_device / cogcraft_device_account` 都在同一个库（`authserver/db.py`）。`modadmin/.env` 没有 `DB_BACKEND` → 默认 `mysql`。
- **进游戏的身份验证**：启动器 `engine/auth.py::yggdrasil_args()` 给游戏进程传 `-Dminecraft.api.session.host={api}/sessionserver` 和 `-Dminecraft.api.services.host=https://api.minecraftservices.com`（**不用 `-javaagent`**，macOS 上 javaagent 会把 JVM 平台编码弄坏，见该文件顶部长注释）。服务端（测试服）启动参数带 `-javaagent:authlib-injector.jar=https://www.cogcraft.top/auth` 且 `online-mode=true` → 握手时调 `/hasJoined`。
- **主服目前仍是 `online-mode=false`、无 authlib-injector**（既定口径：先只改测试服试水）。所以主服的身份验证仍走管理模组 alpha6 jar 里的游戏内 `/l` 登录。

### 3.3 封禁（三处各管一段，modadmin 做同步）

- 数据源一份：MySQL `account_ban`（账号封）+ `cogcraft_device`（设备封，hwid 为 key）+ 服务端原版 `banned-players.json`。
- 执行点：
  1. 启动器登录/刷新 → authserver 返回 403 `COGCRAFT_BANNED`（body 带 `reason/until/wipe`）→ 启动器 `app.py::_ban_triggered()` → `engine/banwipe.py::wipe()` 删本地 `mods/` 与 `config/`。
  2. 服务端握手 → `/hasJoined` 拒绝（`authserver/ban.py::check`）。
  3. 服务端原版名单：`modadmin/bansync.py` 通过 `mgmt_api`（TCP JSON-RPC 25567/25568）调管理模组的 `banlist.get / player.ban / player.unban`，并 inotify 盯两个实例的 `banned-players.json` 做反向导入。
- 官网后台「账号管理」Tab（`feedback/admin/accounts_api.php` → `account.ban/unban/device_ban/...`）→ `accounts.py` → `authserver.ban.cascade_ban` + `bansync.push_now` + 踢人（MCSM 控制台 `kick`）。

### 3.4 管理模组 ⇄ 官网 / 客户端模组

- **公告**：`cogcraft_management` 的 `AnnounceBoardManager` 定期 GET `https://www.cogcraft.top/announcements_api.php`（配置键 `announceBoardApiUrl`，刷新周期 `announceBoardRefreshMinutes`）。官网数据来自 `feedback.db` 的 `announcements` 表（`includes/Announcements.php::active()`）。
- **展示**：没有客户端模组的玩家 → 服务端侧栏记分板（`SidebarHudManager`，objective 名 `cchud`，每 5 秒）；有客户端模组且上报了 `DISPLAY_PIPE` 能力位 → `DisplayModule` 走 `mgmt_v1` 自定义通道下发 `BoardSnapshot` 卡片（客户端 `DisplayPipeline` 渲染 HUD 图标栏 + `BoardScreen`，回执 `display.ack`）。
- **管理模组的外周 API**：`IntegrationModule` 在 `api.json` 指定的 TCP 端口（主服 25567 / 测试服 25568，`tcp_allow` 限内网）说 JSON-RPC 一行一条；方法见 `module/integration/ApiActions.java`（`server.status / players.list / server.say / player.notify / player.kick / player.ban / player.unban / banlist.get / audit.append / client.display` + 背包 `inventory.*`）；token 的 sha256 存在 `config/cogcraft_management/clients.json`，明文在 `~/.hermes/secrets.env` 的 `MGMT_API_TOKEN`。**目前调用方只有 `modadmin/bansync.py`**。
- **客户端模组**（同一个 `cogcraft_management` jar 的 `client/` 包，装在整合包里）：`MgmtClient` 上报能力位 `hwid/notice_hud/display_pipe`，`HwidClient` 算 eid，`DisplayPipeline` 收卡片。通道 `mgmt_v1` 声明为 `optional()`，没装客户端模组也能进服。
- **启动器 ⇄ 管理模组：没有直接代码依赖**，唯一共享是 eid 算法（`启动器/engine/device.py` 与 `cogcraft_management/.../client/HwidClient.java` 同公式 `sha256("cogcraft-hwid-v1|" + machineId + "|" + sorted(macs))`，启动器登录/注册时把 eid 传给 authserver，authserver 写 `cogcraft_device`）。

### 3.5 官网后台 ⇄ modadmin（加密 RPC）

- HK2 上的 `feedback/admin/modadmin_bridge.php::modadmin_rpc()`：AES-256-GCM（key 在 `/www/secrets/cogbridge.php`，与家里 `modadmin/data/api.key` 同一把），AAD=`"{ts}:{nonce}"`，POST 到 `https://cogcraft.top:8898/api/rpc`，body = `{action, args}`。家里侧 `modadmin/auth.py` 验时间窗 + `auth_nonce` 表防重放。
- `modadmin/app.py::ACTIONS` 是全部动作表：`stats / manifest.build / mod.* / target.* / release.* / file.* / settings.* / server.*（服务端模组增删改、配置、核心、重启）/ core.* / fs.*（盘↔库自动对齐）/ account.*（账号管理，来自 `accounts.py`）`。
- 两个后台页面：
  - `feedback/admin/modadmin.php` + `modadmin_api.php`：模组库（客户端/服务端两个 Tab）、配置编辑、发布（`publish`：先 `manifest.build` → 写自托管文件 `file_writes` → 写清单 → 逐条 HTTP 校验，失败回滚）。
  - `feedback/admin/dashboard.php` + `accounts_api.php`：工单后台的「账号管理」Tab（列表/详情/档位/封禁/设备/改密/删号）。
- 部署：`modadmin/deploy_hk2.py` 把官网仓库 `feedback/admin/` 下的 `modadmin.php / modadmin_api.php / modadmin_bridge.php / accounts_api.php` 等推到 HK2（源文件只有官网仓库一份，不另存副本）。

### 3.6 启动器自更新（启动器 ⇄ HK2 + GitHub Release）

- 元数据：`https://www.cogcraft.top/client/launcher/latest.json`（由 `tools/publish_launcher_meta.py` 生成、`ci/deploy_release.py` 在 CI 里上传；平台键 `windows-x64` / `macos-arm64`，每平台多条候选 URL：3 个加速代理前缀 + 直连）。
- 包：GitHub Release（`wyv202011y/cogcraft-launcher`），**不放官网**。`engine/updater.py::fetch_meta/check/download_pkg` → `engine/selfupdate.py::preflight/unpack/build_script` → macOS 用 bash 脚本换包后 `osascript` 弹窗让用户重开（不自动拉起），Windows 用 bat 换包并拉起。

## 4. 数据归属（谁写哪张表 / 哪个文件）

| 数据 | 位置 | 写方 | 读方 |
|---|---|---|---|
| 模组库 / 变体 / 文件表 / 配置正文 / 发布记录 | `modadmin/data/modlib.sqlite`（`mods, mod_version, target, target_mod, target_file, release, setting, changes, fs_event, fs_snapshot, auth_nonce, mcsm_instance`） | modadmin 各 action、`import_jars.py`、`import_configs.py`、`fsync.py` | modadmin、官网后台（经 RPC） |
| 账号、token、档位、封禁、设备、QQ 绑定 | MySQL `nlogin`（`nlogin, yggdrasil_token, yggdrasil_join, qq_binding, bind_code, client_tier, account_ban, cogcraft_device, cogcraft_device_account`） | authserver、`accounts.py`、管理模组（设备表，主服经 `AccountDb` 连 MySQL） | 启动器（经 authserver）、官网后台、管理模组 |
| 测试服设备/账号副本 | `Data_1T/[neoForge-youer]test/config/cogcraft_management/nlogin.db`（SQLite，测试服 `loginBackend=sqlite`） | 测试服管理模组 `HwidModule`（`cogcraft_device*`） | 同左 |
| 服务端原版封禁名单 | 两实例根 `banned-players.json` / `banned-ips.json` | 游戏内 `/ban`、管理模组 `PunishModule`、bansync | bansync、`/hasJoined` 之外的兜底 |
| 公告 / 工单 / 管理员 / 计划板 | HK2 `feedback/feedback.db`（`announcements, tickets, ticket_replies, admin_users, admin_logs, positions, applications, feedbacks, admin_plan`） | 官网后台 | 官网页面、`announcements_api.php` → 管理模组 |
| 启动器本地状态 | 数据目录（macOS `Contents/Frameworks/data`，否则用户目录）`settings.json / filecache.json / launcher.log / auth.json / client/ / client-test/` | 启动器 | 启动器 |

## 5. 跨仓约定（改代码前先看）

1. **改清单结构**：`modadmin/sync.py` 是唯一生成方，启动器 `engine/manifest.py` 是唯一消费方 —— 两边要一起改并跑 `启动器/ci/test_variant_mode.py`。
2. **改认证端点**：`modadmin/authserver/routes/*` 与 `启动器/engine/auth.py` 的 URL 拼法成对；`/auth` 前缀由 HK2 nginx 反代 + `app.mount("/auth")` 决定。
3. **改 eid 算法**：两端必须同改（启动器 `engine/device.py` ↔ 模组 `client/HwidClient.java`），否则设备封落到另一行、封禁失效。
4. **改服务端模组外周 API 方法名/参数**：`cogcraft_management/module/integration/ApiActions.java` ↔ `modadmin/mgmt_api.py`。
5. **改公告 JSON 字段**：`www.cogcraft.top/announcements_api.php` ↔ `AnnounceBoardManager.parse()`。
6. **改 `mgmt_v1` 通道/能力位 wireId**：`Capability` 枚举只能新增不能改名（老客户端按旧 id 上报）。
7. **官网仓库的 `client/` 目录不存在** —— 清单和客户端文件只在 HK2 线上；改清单不要试图从官网仓库找。
8. 文档归属：本文件讲「谁连谁」，各仓库 `ARCHITECTURE.md` 讲「仓库内部怎么分层」，`docs/TRANSITION.md`（仅管理模组仓）讲「管理模组 vs 客户端：谁取代了谁、还有什么没删」。

## 6. 已知断链 / 过时点（核实于 2026-12-20，见各仓 TRANSITION 详述）

- 官网 `banlist.php` 读的是 HK2 本地 `banned-players.json`（内容停在 2026-01/05 的 2 条），**没有任何链路把现在的封禁推过去** → 页面数据实际是旧的。
- 启动器 `engine/crash.py` 里写着上传到 `/feedback/crash_api.php`，该端点在线上 404，且 `app.py` 从未调用 `upload()`（只做本地另存）。
- 主服仍跑 `cogcraft_management-2.0.0-alpha6.jar`（含已退场的 `LoginModule`、`loginEnabled=true`），测试服跑 `2.1.0-alpha1`（无 LoginModule）—— 两服行为不同，详见 `cogcraft_management/docs/TRANSITION.md`。
- 枪战模组与管理模组都会往 `DisplaySlot.SIDEBAR` 发包（objective 名 `gg_side` vs `cchud`），彼此不知道对方在显示什么；装了客户端模组（上报 `display_pipe`）的玩家不受管理模组侧栏影响，**没装客户端模组的玩家对局中侧栏可能被管理模组每 5 秒顶掉**。
