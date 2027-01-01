// Package platform 是启动器唯一的「系统差异层」：操作系统的坑全部收在这里，
// 每个平台一份文件（build tag 隔离）。共享代码只调这里暴露的函数，不再散落
// runtime.GOOS 分支 —— Windows 的修复碰不到 macOS 的代码路径。
//
// 隔离清单：
//   - theme_*       系统深浅色
//   - open_*        打开链接/文件夹
//   - clipboard_*   写剪贴板（Win32 API / pbcopy / xclip）
//   - singleinstance_* 单实例锁（Windows 命名互斥体 / Unix flock）
//   - fileops_*     文件替换/改名的「被占用重试」（Windows 专属问题）
//   - preflight_*   起窗口前的体检（Win10 版本 / WebView2 运行时）
//   - exec_*        子进程隐藏黑框（Windows）
package platform

import (
	"context"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

// RunCapture 跑外部命令，返回 stdout+stderr 合并文本；超时/出错返回 ""（调用方走缺省）。
//
// 关键点（对应 1.x hardware._run 的踩坑）：
//   - CommandContext 到点杀进程；WaitDelay=300ms 强制收掉管道 —— 子进程（PowerShell）
//     背后挂着孙进程占着管道时也不会卡死（Windows 上 WMI 卡住时很常见）；
//   - Windows 上不弹黑框（hideWindow 在 exec_windows.go）。
func RunCapture(ctx context.Context, timeout time.Duration, name string, args ...string) string {
	if timeout <= 0 {
		timeout = 10 * time.Second
	}
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.CommandContext(cctx, name, args...)
	hideWindow(cmd)
	cmd.WaitDelay = 300 * time.Millisecond
	out, err := cmd.CombinedOutput()
	if len(out) == 0 && err != nil {
		return ""
	}
	return string(out)
}

// RunHidden 起一个后台进程（打开链接之类），不等它结束；Windows 不弹黑框。
func RunHidden(cwd string, name string, args ...string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	hideWindow(cmd)
	if cwd != "" {
		cmd.Dir = cwd
	}
	return cmd.Start()
}

// feedCommand 把一段文本喂给命令的标准输入（pbcopy / xclip 这类剪贴板工具）。
func feedCommand(name string, args []string, stdin string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	hideWindow(cmd)
	cmd.Stdin = strings.NewReader(stdin)
	return cmd.Run() == nil
}

// HideWindow 给包外调用方（bench 等自己组 exec.Cmd 的地方）用的隐藏窗口开关。
func HideWindow(cmd *exec.Cmd) { hideWindow(cmd) }

// IsWindows 让共享代码不用直接散落 runtime.GOOS 判断（平台能力差异统一走这里）。
func IsWindows() bool { return runtime.GOOS == "windows" }

// IsMac 同理（自更新搬用户数据只在 macOS 需要）。
func IsMac() bool { return runtime.GOOS == "darwin" }
