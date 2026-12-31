# WebView2 .NET SDK 覆盖包（1.0.4443.33）

- **来源**：https://github.com/r0x0r/pywebview @ master（commit `51634ffd`，`[EdgeChromium] Update WebView2 runtime to 1.0.4443.33 (#1961)`，2026-12-30）。
  取 `webview/lib/runtimes/win-*/native/WebView2Loader.dll`；`Core.dll` / `WinForms.dll` 取 **`webview/lib/net462/`** 那一份（见下）。
- **为什么**：pip 装到的 pywebview 6.2.1 自带的是 **1.0.3856.49**（配套 Runtime 146，4 月版）；
  玩家机的系统 WebView2 Runtime 已是 159/160（12 月）。上游 12-14、12-30 两次只升了这几个 DLL
  （1.0.4402.50 → 1.0.4443.33），没发新版本，所以 pip 永远拿不到新的。
- ⚠️ **WinForms.dll 必须用 master `lib/net462/` 那一份，不能用顶层 `lib/` 的**：
  上游 commit `ec11e828`（2026-10-19，#1832，coreclr with a .NET Framework fallback）之后，master 的
  `lib/` 顶层 Core/WinForms 换成了 **coreclr（netstandard2.0）** 版（AssemblyRef：System.Runtime 4.2 /
  System.Drawing.Common …），`.NET Framework` 的 pythonnet 载不进去；`lib/net462/` 才是给 .NET Framework
  用的（AssemblyRef：mscorlib 4.0 / System.Windows.Forms 4.0 …，跟 6.2.1 原来带的同构）。
  1.2.34 拿了顶层 `lib/` 的 WinForms.dll（39320 B）→ 每台 Windows 机 `import edgechromium` 抛 ImportError
  → 被 pywebview 的 `import_winforms` 吞成 `WebViewException: You must have pythonnet installed in order to use
  pywebview.` → 1.2.35 换成 net462 那份（38768 B）修好。`Core.dll` 两份字节相同（sha 一致），取哪份都一样。
  6.2.1 没有 master 的 coreclr 路由（`_pythonnet.py` / runtimeconfig.json），所以绝不能把 coreclr 版 DLL 塞给它。
- **怎么进包**：`ci/build.py` 在 Windows 打包前调 `overlay_webview2_sdk()`，按同样的相对路径覆盖进
  当前 venv 的 `site-packages/webview/`；打完包 `verify_webview2_sdk_in_dist()` 再核一次进包的
  `Microsoft.Web.WebView2.Core.dll` 大小（713072 = 新 SDK，649800 = 老 SDK）。
- 只换 DLL 字节，pywebview 的 Python 代码一行不改。
- 以后 pywebview 发新版且自带 SDK ≥ 1.0.4443.33 时，删掉这个目录与 build.py 里两处调用即可。

## 校验值

| 文件（相对 webview 包目录） | 字节 | sha256 |
|---|---|---|
| `lib/Microsoft.Web.WebView2.Core.dll` | 713072 | `93698a7f03ad4eb61e011223bb705e3c1a2a8b8d0585208b0db3fb09c6367816` |
| `lib/Microsoft.Web.WebView2.WinForms.dll`（net462 版） | 38768 | `ef557532dbb4c668cb3a0d56b8aae45266ec7a2e175da6c20180abf9a97787e0` |
| `lib/runtimes/win-x64/native/WebView2Loader.dll` | 195440 | `dd047a017443d2464760e48a135908e95a87d4b2a08e12e2b60ce54d94596044` |
| `lib/runtimes/win-x86/native/WebView2Loader.dll` | 155504 | `12cdac443313d916fd66d061bc5f9bfb519962175465e9f26fcfb7246b4abd63` |
| `lib/runtimes/win-arm64/native/WebView2Loader.dll` | 180080 | `15afef357461db3a8e775c924f709b6d57c721227b9ae01ac9dc87ea4d02f0f3` |

`strings -el lib/Microsoft.Web.WebView2.Core.dll | grep -E '^[0-9.]+$'` 应见 `1.0.4443.33` 与 `160.0.4443.33`。
