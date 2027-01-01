//go:build desktop

// CogCraft 启动器 2.0 入口（桌面窗口版：Wails v3 + 系统 WebView）。
// 构建：go build -tags desktop（Windows/macOS）。
package main

import (
	"embed"
	"fmt"
	"io/fs"
	"os"

	"cogcraft.top/launcher/internal/shell"
)

// UI 资源内嵌（ui/ 目录 17 个脚本 + index.html + style.css，2.0 沿用 1.x 的界面）
//
//go:embed all:ui
var uiFiles embed.FS

// 运行期窗口图标（Windows 任务栏 / macOS Dock 用；exe 文件图标由 tools/genwinres 生成）
//
//go:embed assets/icon.png
var iconPNG []byte

func main() {
	sub, err := fs.Sub(uiFiles, "ui")
	if err != nil {
		fmt.Fprintln(os.Stderr, "内嵌 UI 资源损坏:", err)
		os.Exit(2)
	}
	os.Exit(shell.Run(sub, iconPNG))
}
