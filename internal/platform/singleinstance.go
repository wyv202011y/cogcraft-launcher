package platform

import (
	"os"
	"sync"
)

var (
	siMu   sync.Mutex
	siHeld bool
)

// AcquireSingleInstance 尝试拿单实例锁。true = 可以继续启动；false = 已经有一个在跑。
//
// 为什么需要：Windows 上双击两次 exe 就是两个进程，两个 WebView2 抢同一个用户数据目录
// 直接白屏/未响应（macOS 双击 .app 由 LaunchServices 合并，没这问题）。
// 拿不到锁的意外（权限、API 缺失）按「允许启动」处理 —— 宁可多开一次，不能因为锁把玩家挡住。
// COGCRAFT_ALLOW_MULTI=1 跳过（多开调试用）。
func AcquireSingleInstance(name string) bool {
	siMu.Lock()
	defer siMu.Unlock()
	if siHeld {
		return true
	}
	if os.Getenv("COGCRAFT_ALLOW_MULTI") == "1" {
		return true
	}
	if acquireOSLock(name) {
		siHeld = true
		return true
	}
	return false
}
