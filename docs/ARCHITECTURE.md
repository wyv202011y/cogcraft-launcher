# cogcraft-launcher — 架构文档

> 跨仓库怎么连：见同目录 `INTEROP.md`。本文件只讲这个仓库内部怎么分层、每个文件干什么、改哪里会连累谁。
> 实测于 2026-12-20（v1.2.15，`master`，dirty=0）。

## 一、这是什么

CogCraft 像素工坊的**玩家启动器**：一个用 Python 写、pywebview 装壳、PyInstaller 打包的桌面程序。
它**不携带任何模组/资源**，只负责：拉清单 → 比对本地 → 下缺失/改动的文件 → 拼 JVM 参数 → 起游戏 → 收崩溃日志 → 自我更新。

- 入口：`app.py`（1990 行，单文件 `Api` 类 350 起，`main()` 在 1909）
- 版本号：`app.py` 顶部 `VERSION = "1.2.15"`（发版只改这里 + tag）
- 打包：`cogcraft.spec`（PyInstaller），CI 在 `.github/workflows/`（推 tag 触发，三平台出包 → GitHub Release → 更新 `latest.json`）
- 界面：`ui/index.html` + `ui/js/*.js`（原生 JS，无构建步骤，按 `00→13` 编号顺序 `<script>` 加载）

## 二、目录与职责

```
app.py                 桥接层：Api 类（前端 JS 调 window.pywebview.api.* 的每个方法都在这里）
                        + 数据目录/Java 探测/设置读写/主循环
engine/                纯逻辑，不碰界面（可单测；ci/ 下 18 个脚本就是测这一层）
  manifest.py          拉清单 + 缓存 + 变体选择(pick_variant) + plan_sync / extra_mods / missing_mods
  pipeline.py          安装流水线：DISK → LOADER → LIBRARIES → ASSETS → FILES → DONE（Pipeline(tier=)）
  net.py               唯一网络栈：get / get_conditional(ETag) / download_to(Range 续传+on_chunk) / 重试
                        + 内网回落 lan_site_url / lan_auth_url（192.168.3.40:25585 / :8899）
  libraries.py         拉 Minecraft 本体 + NeoForge 加载器 + 依赖库（mojang / neoforge maven）
  assets.py            资源索引（objects 按 sha1 存）
  launch.py            拼命令行、写 servers.dat / options.txt 必要项、起子进程、读退出码
  jvm.py               按硬件选 JVM 参数（GC、堆、-D 选项）
  hardware.py          硬件探测（CPU/内存/磁盘/核显）→ 给 benchmark 与内存默认值用
  bench.py             跑分（决定默认内存与档位）
  auth.py              外置登录：注册/登录/刷新/档位 + yggdrasil_args() 生成 -D 参数
  device.py            设备指纹 eid（必须与模组 HwidClient.java 同算法，见 INTEROP §5）
  banwipe.py           收到 403 COGCRAFT_BANNED 时删本地 mods/ 与 config/
  crash.py             崩溃日志识别（classify / suspect_mods）+ 打包导出
  selfupdate.py        自更新：preflight / unpack / build_script（macOS bash、Windows bat）/ adopt_legacy_data
  updater.py           拉 latest.json → 选平台包 → download_pkg（进度 on_chunk）
  patch_installer.py   安装器补丁（首次安装引导）
  shutdown.py          退出前收尾（停子进程、落盘）
ui/js/                 前端：00-bridge-api(桥) 01-core 02-events 03-selfupdate 04-render 05-ui-bind
                        06-steps 07-bench 08-wizard 09-bench-install 10-account 11-links 12-donate 13-theme
ci/                    回归脚本（18 个 test_*.py）+ build.py + deploy_release.py + prepare_jre.py
tools/                 build_manifest.py（旧，已被 modadmin 取代）、publish_launcher_meta.py（写 latest.json）、
                        upload_nf_mirror.py、cf_index.json
scripts/               check_download_live.py / check_ui_panels.py / check_variant_pick.py
docs/                  INTEROP.md（本仓库视角的互联说明）+ 本文件
```

## 三、app.py 里几组容易混的东西

### 3.1 数据目录（三个概念）
- `userdata_dir()`：用户可见的文档目录；
- `bundle_data_dir()`：打包后在 app 包内（macOS 是 `Contents/Frameworks/data`，**不是** `Contents/Resources/data`）；
- `appdata_dir()`：真正落盘的地方 —— 打包态 = `bundle_data_dir()`，开发态 = 用户目录。`selfupdate.keep_dirs_for()` 就是按这个反推要搬哪些目录（`client/`、`client-test/`、`settings.json`、`filecache.json`、`auth.json`、`logs/`）。
- `migrate_legacy_data()` / `adopt_legacy_data()`：老版本目录结构搬到新位置。

### 3.2 档位（tier）与变体（variant）
- `tier()`：`normal / beta / admin`，来自 authserver `/client/tier`，`refresh_tier()` 带 6 小时 TTL（`app.py:593`），由 `_refresh_tier_bg()` 异步拉。
- `mode()`：`normal`（正式）/ `test`（测试），用户在向导里切，存 `settings.json`。
- `variant_family()` = mode 对应的家族（`full` / `simple`）；`resolve_variant_id()` 拼成 `full` / `simple` / `test-full` / `test-simple`；`effective_manifest()` 把清单裁成只含该变体。
- **坑（1.2.14 修过）**：`manifest.pick_variant(mf, variant_id, tier)` 的 `tier` 不能缺省 —— 缺省会按 `normal` 过滤，`access=beta` 的 `test-*` 被滤掉后静默回退 `vars_[0]`=`full`。`Pipeline` 也要传 `tier=`。

### 3.3 后台线程
- `_run_bg(fn, ...)`：通用后台线程；
- `start_update_watch()`：每 5 分钟带 ETag 轮询清单（304 直接跳过）；
- `_worker()`：安装流水线线程（`self._abort` 取消）；
- `_launch_wrapper()`：起游戏并等退出 → 读退出码 → 必要时 `export_crash_log()`。

## 四、启动主流程（从点「启动」到进游戏）

```
Api.start() → _worker()
  └ Pipeline(tier=self.tier()).run()             engine/pipeline.py
      ├ DISK       查盘：空间、Java、游戏目录
      ├ LOADER     下载/解压 Minecraft + NeoForge（engine/libraries.py）
      ├ LIBRARIES  依赖库
      ├ ASSETS     资源索引（engine/assets.py）
      ├ FILES      按清单 files[] 核对 sha1 → 下缺的；delete[] → 删多余的
      └ DONE       state() 报 ready
Api.launch() → _launch_now(java)
  ├ auth.token() → 有 token 走外置登录：yggdrasil_args() 拼 -D 参数
  ├ jvm.build_args()（engine/jvm.py）
  └ subprocess.Popen(...)  →  _launch_wrapper() 等退出
```

`_launch_now` 之前还有：`set_mode` 决定进正式服还是测试服（`server` / `server_test` 两个字段）、`_purge_mods()` 清理切换变体时要删的模组。

## 五、自更新（v1.2.12–1.2.15 大改过）

- `updater.fetch_meta()` → `https://www.cogcraft.top/client/launcher/latest.json`
- `updater.check(meta, VERSION, key="macos-arm64"|"windows-x64")` → 比较版本
- `updater.download_pkg()`：走 `net.download_to(..., on_chunk=, expect_size=)`，进度映射 0→0.85，校验 0.9→1.0（**必须传 on_chunk**，否则界面只显示 0%）
- `selfupdate.preflight()`：检查同卷可写 —— 探测点要沿「已存在的祖先」找（`.cogcraft-update` 启动时会被 `cleanup_leftovers()` 删掉，直接 stat 必抛）
- `selfupdate.unpack()` → `build_script()`：
  - macOS：bash 脚本等旧进程退出 → `mv` 旧包到 `.cogcraft-old` → 新包就位 → `xattr -dr com.apple.quarantine` → 搬数据（失败回滚）→ `osascript display dialog` 让用户**自己重开**（不自动拉起）
  - Windows：bat 换包 + 拉起 + marker + 回滚
- 兜底下载：`FALLBACK_DOWNLOAD_URL` 指向 GitHub Release latest（`links.download` 曾指向空目录 403）

## 六、外置登录（engine/auth.py）

- `api_base(manifest)`：取清单 `auth.api`（`https://www.cogcraft.top/auth`），没给回落 `http://127.0.0.1:8081`
- 端点：`/register` `/authenticate` `/refresh` `/validate` `/invalidate` `/signout` `/client/tier` `/bind/code` `/bind/status`
- `yggdrasil_args()`：**用 `-D` 参数而不是 `-javaagent`**（macOS + Temurin 21 上任何 javaagent 都会 `InternalError: platform encoding not initialized`，见函数上方 20 行注释）
- `device.py`：eid 算法 `sha256("cogcraft-hwid-v1|" + machineId + "|" + sorted(macs))`；登录/注册时随请求带上 → authserver 记 `cogcraft_device`
- 被 403 `COGCRAFT_BANNED` 命中 → `_ban_triggered()` → `banwipe.wipe()` 删本地 `mods/` 与 `config/`

## 七、界面（ui/js）

| 文件 | 管什么 |
|---|---|
| `00-bridge-api.js` | 对 `window.pywebview.api` 的封装（所有前端调后端都过这里） |
| `01-core.js` | 全局状态、工具函数 |
| `02-events.js` | 事件总线 |
| `03-selfupdate.js` | 橙色胶囊更新提示 / 进度 / 重启提示 |
| `04-render.js` | 渲染工具 |
| `05-ui-bind.js` | 绑定 |
| `06-steps.js` | 安装步骤条 |
| `07-bench.js` / `09-bench-install.js` | 跑分面板 / 跑分安装 |
| `08-wizard.js` | 首次向导（模式选择、游戏目录、账号） |
| `10-account.js` | 账号面板（注册/登录/登出/QQ 绑定） |
| `11-links.js` / `12-donate.js` | 外链 / 赞助提示 |
| `13-theme.js` | 主题（深色 + 冷蓝 token `--tone-c0dff6`/`--accent`） |

## 八、回归与发版

- 回归：`ci/test_*.py` 共 18 个，跑法 `env -u PYTHONPATH -u VIRTUAL_ENV -u PYTHONHOME python3 ci/test_xxx.py`（本机有 hermes 的 venv 会串）。常用：`test_selfupdate.py`（48 条）、`test_variant_mode.py`、`test_update_progress.py`、`test_lan_fallback.py`、`test_tier_auto.py`、`test_yggdrasil_env.py`。
- 发版三步（模板）：
  1. 改 `app.py` 的 `VERSION` + commit
  2. `git tag -a v<ver>-<日期> -m ...` 双推（`origin`=Gitee `master`，`github`=GitHub `master`）
  3. 轮询 `gh run view <id> -R wyv202011y/cogcraft-launcher --json status,conclusion` → 成功后 Release 4 附件 + `latest.json` 自动更新
  - 升过版本号**别随便重跑 deploy**；macOS runner 排队 ~15 分钟被 cancelled 就 `gh run rerun <id> --failed`。
- 校验链：`scratch/launcher_verify/verify_update_chain.py --platform macos-arm64 --old <旧版>`。

## 九、已知的坑 / 未做

- `engine/crash.py` 里 `upload()` 指向的 `/feedback/crash_api.php` 线上 404，且 `app.py` 从不调用它 —— 目前崩溃只做本地另存（`export_crash_log()`）。
- 崩溃分类器把 `ModLoadingCrashException` 归到 `graphics / org.lwjgl`（未修，仅影响文案）。
- 代码级更新（只换 `app.py`/`engine`/`ui`，不重下整包）未做：需要把 PyInstaller 入口改成 `boot.py` 垫片。
- Windows 安装 exe 未做。
- `tools/build_manifest.py` 是旧链路（清单现由 modadmin 生成），保留仅作参考。
- 打包产物/备份文件：`app.py.bak-*`、`engine/*.py.bak-*`、`ui/js/*.bak-*` 在工作区里（未入库或已入库？以 `git ls-files` 为准），别当正式代码改。
- 版本号 `1.2.15` 的 `latest.json` 在线上；`dist/`、`build/`、`tmp/`、`ui-shots/` 是构建/截图产物，不入库。
