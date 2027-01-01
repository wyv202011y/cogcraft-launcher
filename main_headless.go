//go:build !desktop

// 默认构建（不带 -tags desktop）只是个占位：桌面窗口需要 Wails + 系统 WebView 依赖。
package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "cogcraft 2.0：此构建不含窗口。桌面版请用 -tags desktop 构建"+
		"（Windows/macOS；Linux 构建需要 GTK4/WebKitGTK 开发包）。详见 docs/plans/2027-01-01-go-rewrite-plan.md")
	os.Exit(2)
}
