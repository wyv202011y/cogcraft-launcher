# WebView2 .NET SDK 覆盖包（1.0.4443.33）

- **来源**：https://github.com/r0x0r/pywebview @ master（commit `51634ffd`，`[EdgeChromium] Update WebView2 runtime to 1.0.4443.33 (#1961)`，2026-12-30）
  取的是 `webview/lib/` 下这几个同名 DLL（Core / WinForms）+ `webview/lib/runtimes/win-*/native/WebView2Loader.dll`。
- **为什么**：pip 装到的 pywebview 6.2.1 自带的是 **1.0.3856.49**（配套 Runtime 146，4 月版）；
  玩家机的系统 WebView2 Runtime 已是 159/160（12 月）。上游 12-14、12-30 两次只升了这几个 DLL
  （1.0.4402.50 → 1.0.4443.33），没发新版本，所以 pip 永远拿不到新的。
- **怎么进包**：`ci/build.py` 在 Windows 打包前调 `overlay_webview2_sdk()`，按同样的相对路径覆盖进
  当前 venv 的 `site-packages/webview/`；打完包 `verify_webview2_sdk_in_dist()` 再核一次进包的
  `Microsoft.Web.WebView2.Core.dll` 大小（713072 = 新 SDK，649xxx = 老 SDK）。
- 只换 DLL 字节，pywebview 的 Python 代码一行不改（上游这两次提交也没动任何 .py）。
- 以后 pywebview 发新版且自带 SDK ≥ 1.0.4443.33 时，删掉这个目录与 build.py 里两处调用即可。

## 校验值

| 文件（相对 webview 包目录） | 字节 | sha256 |
|---|---|---|
| `lib/Microsoft.Web.WebView2.Core.dll` | 713072 | `93698a7f03ad4eb61e011223bb705e3c1a2a8b8d0585208b0db3fb09c6367816` |
| `lib/Microsoft.Web.WebView2.WinForms.dll` | 39320 | `64165ec9aa8ec6c7e18af9eb73a5f5838048f2701bff0a83f82fec98f016f4f7` |
| `lib/runtimes/win-x64/native/WebView2Loader.dll` | 195440 | `dd047a017443d2464760e48a135908e95a87d4b2a08e12e2b60ce54d94596044` |
| `lib/runtimes/win-x86/native/WebView2Loader.dll` | 155504 | `12cdac443313d916fd66d061bc5f9bfb519962175465e9f26fcfb7246b4abd63` |
| `lib/runtimes/win-arm64/native/WebView2Loader.dll` | 180080 | `15afef357461db3a8e775c924f709b6d57c721227b9ae01ac9dc87ea4d02f0f3` |

`strings -el lib/Microsoft.Web.WebView2.Core.dll | grep -E '^[0-9.]+$'` 应见 `1.0.4443.33` 与 `160.0.4443.33`。
