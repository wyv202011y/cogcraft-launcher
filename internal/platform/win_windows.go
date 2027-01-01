//go:build windows

package platform

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows/registry"

	"cogcraft.top/launcher/internal/timex"
)

var (
	modUser32   = syscall.NewLazyDLL("user32.dll")
	modKernel32 = syscall.NewLazyDLL("kernel32.dll")
	modNtdll    = syscall.NewLazyDLL("ntdll.dll")

	procMessageBoxW         = modUser32.NewProc("MessageBoxW")
	procFindWindowW         = modUser32.NewProc("FindWindowW")
	procShowWindow          = modUser32.NewProc("ShowWindow")
	procSetForegroundWindow = modUser32.NewProc("SetForegroundWindow")
	procOpenClipboard       = modUser32.NewProc("OpenClipboard")
	procEmptyClipboard      = modUser32.NewProc("EmptyClipboard")
	procSetClipboardData    = modUser32.NewProc("SetClipboardData")
	procCloseClipboard      = modUser32.NewProc("CloseClipboard")

	procGlobalAlloc  = modKernel32.NewProc("GlobalAlloc")
	procGlobalLock   = modKernel32.NewProc("GlobalLock")
	procGlobalUnlock = modKernel32.NewProc("GlobalUnlock")
	procGlobalFree   = modKernel32.NewProc("GlobalFree")
	procCreateMutexW = modKernel32.NewProc("CreateMutexW")

	procRtlGetVersion = modNtdll.NewProc("RtlGetVersion")

	singleInstanceHandle uintptr // 持有到进程退出：句柄一关锁就没了
)

// ── 单实例 ──

func acquireOSLock(name string) bool {
	n, err := syscall.UTF16PtrFromString(`Local\` + name)
	if err != nil {
		return true
	}
	h, _, lerr := procCreateMutexW.Call(0, 0, uintptr(unsafe.Pointer(n)))
	if h == 0 { // 互斥体都建不出来：别拦人
		return true
	}
	if errno, ok := lerr.(syscall.Errno); ok && errno == 183 { // ERROR_ALREADY_EXISTS
		_ = syscall.CloseHandle(syscall.Handle(h))
		return false
	}
	singleInstanceHandle = h
	return true
}

// FocusExisting 把已经开着的那个窗口还原并拉到前台（按标题找，命中任一即可）。
func FocusExisting(titles ...string) bool {
	for _, t := range titles {
		p, err := syscall.UTF16PtrFromString(t)
		if err != nil {
			continue
		}
		h, _, _ := procFindWindowW.Call(0, uintptr(unsafe.Pointer(p)))
		if h != 0 {
			procShowWindow.Call(h, 9) // SW_RESTORE
			procSetForegroundWindow.Call(h)
			return true
		}
	}
	return false
}

// ── 主题 ──

// Theme 系统深浅色：读「应用」那一项（AppsUseLightTheme，不是 SystemUsesLightTheme）。
func Theme() string {
	k, err := registry.OpenKey(registry.CURRENT_USER,
		`Software\Microsoft\Windows\CurrentVersion\Themes\Personalize`, registry.QUERY_VALUE)
	if err != nil {
		return "dark"
	}
	defer k.Close()
	v, _, err := k.GetIntegerValue("AppsUseLightTheme")
	if err != nil {
		return "dark"
	}
	if v != 0 {
		return "light"
	}
	return "dark"
}

// ── 打开链接/文件夹 ──

func OpenTarget(target, cwd string) error {
	return RunHidden(cwd, "rundll32.exe", "url.dll,FileProtocolHandler", target)
}

// ── 剪贴板（Win32 CF_UNICODETEXT，纯 syscall，不依赖任何外部命令）──

// CopyText 写系统剪贴板；剪贴板被别的程序短暂占着时重试半秒。
func CopyText(text string) bool {
	opened := false
	for i := 0; i < 20; i++ {
		r, _, _ := procOpenClipboard.Call(0)
		if r != 0 {
			opened = true
			break
		}
		timex.Sleep(context.Background(), 50*time.Millisecond)
	}
	if !opened {
		return false
	}
	defer procCloseClipboard.Call()

	procEmptyClipboard.Call()
	u16, err := syscall.UTF16FromString(text)
	if err != nil {
		return false
	}
	size := uintptr(len(u16) * 2)
	h, _, _ := procGlobalAlloc.Call(0x0002, size) // GMEM_MOVEABLE
	if h == 0 {
		return false
	}
	p, _, _ := procGlobalLock.Call(h)
	if p == 0 {
		procGlobalFree.Call(h)
		return false
	}
	dst := unsafe.Slice((*uint16)(unsafe.Pointer(p)), len(u16))
	copy(dst, u16)
	procGlobalUnlock.Call(h)
	r, _, _ := procSetClipboardData.Call(13, h) // CF_UNICODETEXT
	if r == 0 {
		procGlobalFree.Call(h)
		return false
	}
	return true
}

// ── 原生弹框（不依赖 WebView —— 界面起不来时也能把原因说清楚）──

func Alert(title, text string) {
	tp, _ := syscall.UTF16PtrFromString(title)
	bp, _ := syscall.UTF16PtrFromString(text)
	procMessageBoxW.Call(0, uintptr(unsafe.Pointer(bp)), uintptr(unsafe.Pointer(tp)), 0x10)
}

// ── 起窗口前体检 ──

const (
	webview2GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
	// WebView2 下载页（Evergreen Bootstrapper）
	WebView2DownloadURL = "https://developer.microsoft.com/microsoft-edge/webview2/"
)

type rtlOsVersionInfo struct {
	Size              uint32
	Major             uint32
	Minor             uint32
	Build             uint32
	PlatformID        uint32
	CSDVersion        [128]uint16
	ServicePackMajor  uint16
	ServicePackMinor  uint16
	SuiteMask         uint16
	ProductType       byte
	Reserved          byte
}

func windowsBuild() (major, build uint32, ok bool) {
	var v rtlOsVersionInfo
	v.Size = uint32(unsafe.Sizeof(v))
	r, _, _ := procRtlGetVersion.Call(uintptr(unsafe.Pointer(&v)))
	if r != 0 {
		return 0, 0, false
	}
	return v.Major, v.Build, true
}

func webview2Version() string {
	sub := `Microsoft\EdgeUpdate\Clients\` + webview2GUID
	for _, c := range []struct {
		root registry.Key
		path string
	}{
		{registry.LOCAL_MACHINE, `SOFTWARE\WOW6432Node\` + sub},
		{registry.LOCAL_MACHINE, `SOFTWARE\` + sub},
		{registry.CURRENT_USER, `SOFTWARE\` + sub},
	} {
		k, err := registry.OpenKey(c.root, c.path, registry.QUERY_VALUE)
		if err != nil {
			continue
		}
		v, _, err := k.GetStringValue("pv")
		k.Close()
		v = strings.TrimSpace(v)
		if err == nil && v != "" && v != "0.0.0.0" {
			return v
		}
	}
	return ""
}

// HasWebView2 系统有没有 WebView2 Runtime（注册表优先，兜底看安装目录）。
func HasWebView2() bool {
	if webview2Version() != "" {
		return true
	}
	for _, base := range []string{os.Getenv("ProgramFiles(x86)"), os.Getenv("ProgramFiles"), os.Getenv("LOCALAPPDATA")} {
		if base == "" {
			continue
		}
		p := filepath.Join(base, "Microsoft", "EdgeWebView", "Application")
		if ents, err := os.ReadDir(p); err == nil && len(ents) > 0 {
			return true
		}
	}
	return false
}

// Preflight 起窗口之前的体检；不通过返回给玩家看的原因（非空）。非 Windows 直接 nil。
// Go/Wails 版只需要查「Win10 版本」和「WebView2 运行时」——
// 1.x 的 .NET/pythonnet 两项是 pywebview 专属，2.0 不存在。
func Preflight() error {
	if major, build, ok := windowsBuild(); ok {
		if major < 10 || (major == 10 && build != 0 && build < 10240) {
			return fmt.Errorf("这个启动器需要 Windows 10（64 位）或更高版本。\n\n当前系统版本：%d.%d\n\n"+
				"Windows 7 / 8 / 8.1 已不再被支持（游戏用的 Java 21 与界面组件都不支持）。", major, build)
		}
	}
	if !HasWebView2() {
		return fmt.Errorf("这台电脑缺少「Microsoft Edge WebView2 运行时」，启动器界面要用它。\n\n"+
			"装一次就好（约 2MB，一分钟内，装完不用重启）：\n%s\n\n"+
			"打开上面的页面，下载「Evergreen Bootstrapper (x64)」安装，然后再打开启动器。", WebView2DownloadURL)
	}
	return nil
}

// errnoIsLock 判断是不是「文件被占用」类错误（ACCESS_DENIED / SHARING_VIOLATION / LOCK_VIOLATION）。
func errnoIsLock(err error) bool {
	var errno syscall.Errno
	if errors.As(err, &errno) {
		switch errno {
		case 5, 32, 33:
			return true
		}
	}
	return false
}

var (
	procOpenProcess      = modKernel32.NewProc("OpenProcess")
	procSetPriorityClass = modKernel32.NewProc("SetPriorityClass")
	procCloseHandle      = modKernel32.NewProc("CloseHandle")
)

// BoostPriority 把游戏进程提到「高」优先级（1% low 过低时下一次启动用一次）。
func BoostPriority(pid int) bool {
	h, _, _ := procOpenProcess.Call(0x0200, 0, uintptr(pid)) // PROCESS_SET_INFORMATION
	if h == 0 {
		return false
	}
	r, _, _ := procSetPriorityClass.Call(h, 0x80) // HIGH_PRIORITY_CLASS
	procCloseHandle.Call(h)
	return r != 0
}
