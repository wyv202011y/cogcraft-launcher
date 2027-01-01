//go:build desktop

// Package shell 是 Wails v3 原生窗口外壳（对应 1.x Python 侧的 pywebview 宿主）。
// 构建：在 Windows/macOS 上 `go build -tags desktop`（Linux 构建需要 GTK4/WebKitGTK 开发包，
// 本机不做；别的平台不需要）。
package shell

import (
	"bytes"
	_ "embed"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/wailsapp/wails/v3/pkg/application"
	"github.com/wailsapp/wails/v3/pkg/events"

	"cogcraft.top/launcher/internal/app"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/platform"
	"cogcraft.top/launcher/internal/store"
)

//go:embed bridge.js
var bridgeJS string

// Run 启动窗口；返回进程退出码。icon 是运行期应用图标（PNG；Windows/macOS 都由 Wails 设到窗口/Dock）。
func Run(uiFS fs.FS, icon []byte) int {
	if exe, err := os.Executable(); err == nil {
		store.Init(filepath.Dir(exe))
	}
	dataDir := store.DataDir()
	if err := logging.Init(logging.Options{Dir: filepath.Join(dataDir, "logs")}); err != nil {
		// 日志落不了盘也要能启动，stderr 已经有一行错
		_ = err
	}
	defer logging.Close(2 * time.Second)
	logging.Infof("app", "启动 版本=%s 数据目录=%s ui=%s", app.Version, dataDir, uiHint(uiFS))

	// 起窗口前体检（仅 Windows：Win10 版本 / WebView2 运行时；不通过用原生弹框说清原因）
	if err := platform.Preflight(); err != nil {
		logging.Errorf("preflight", "%v", err)
		platform.Alert("cogcraft 启动器", err.Error())
		return 1
	}
	// 单实例：Windows 上双击两次会起两个 WebView2 抢同一个用户数据目录 → 白屏。
	// 拿不到锁就把已有窗口拉到前台并退出；macOS 由系统合并，这里同样安全（flock）。
	if !platform.AcquireSingleInstance("cogcraft-launcher") {
		logging.Infof("app", "已有实例在运行，唤起已有窗口后退出")
		platform.FocusExisting("像素工坊", "cogcraft")
		return 0
	}

	backend := app.New(dataDir)

	wailsApp := application.New(application.Options{
		Name:        "cogcraft",
		Description: "像素工坊启动器",
		Icon:        icon,
		Services: []application.Service{
			application.NewService(backend),
		},
		Assets: application.AssetOptions{
			Handler:        application.BundledAssetFileServer(uiFS),
			Middleware:     injectBridge,
			DisableLogging: true,
		},
		Mac: application.MacOptions{ApplicationShouldTerminateAfterLastWindowClosed: true},
		PanicHandler: func(d *application.PanicDetails) {
			logging.Errorf("panic", "%v\n%s", d.Error, d.FullStackTrace)
		},
	})

	win := wailsApp.Window.NewWithOptions(application.WebviewWindowOptions{
		Title:            "像素工坊",
		Width:            1280,
		Height:           800,
		MinWidth:         1024,
		MinHeight:        640,
		BackgroundColour: application.NewRGBA(0x12, 0x14, 0x19, 0xff),
		URL:              "/",
	})

	// 后端事件 → 前端（异步推送；前端还有 300ms poll() 兜底）
	backend.SetEmitter(func(kind string, payload map[string]any) {
		win.EmitEvent("cogcraft:event", map[string]any{"kind": kind, "data": payload})
	})

	win.OnWindowEvent(events.Common.WindowClosing, func(_ *application.WindowEvent) {
		logging.Infof("quit", "窗口关闭")
	})

	if err := wailsApp.Run(); err != nil {
		logging.Errorf("fatal", "退出: %v", err)
		return 1
	}
	return 0
}

func uiHint(uiFS fs.FS) string {
	if _, err := fs.Stat(uiFS, "index.html"); err != nil {
		return "缺少 index.html（ui 资源没打进包）"
	}
	return "ok"
}

// ── 资源中间件：把 bridge.js 注入 index.html 并在 /__bridge.js 提供它 ──

type bufWriter struct {
	hdr    http.Header
	status int
	buf    bytes.Buffer
}

func (w *bufWriter) Header() http.Header {
	if w.hdr == nil {
		w.hdr = http.Header{}
	}
	return w.hdr
}

func (w *bufWriter) WriteHeader(code int) {
	if w.status == 0 {
		w.status = code
	}
}

func (w *bufWriter) Write(b []byte) (int, error) { return w.buf.Write(b) }

func injectBridge(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/__bridge.js" {
			w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
			w.Header().Set("Cache-Control", "no-store")
			_, _ = io.WriteString(w, bridgeJS)
			return
		}
		if r.URL.Path != "/" && r.URL.Path != "/index.html" {
			next.ServeHTTP(w, r)
			return
		}
		rec := &bufWriter{}
		next.ServeHTTP(rec, r)
		if rec.status == 0 {
			rec.status = http.StatusOK
		}
		body := rec.buf.String()
		inject := "<script type=\"module\" src=\"/__bridge.js\"></script>\n"
		if i := strings.Index(body, "</head>"); i >= 0 && !strings.Contains(body, "/__bridge.js") {
			body = body[:i] + inject + body[i:]
		}
		for k, vv := range rec.hdr {
			for _, v := range vv {
				w.Header().Add(k, v)
			}
		}
		// 注入后长度会变，去掉原始 Content-Length 让 net/http 自己算
		w.Header().Del("Content-Length")
		w.WriteHeader(rec.status)
		_, _ = io.WriteString(w, body)
	})
}
