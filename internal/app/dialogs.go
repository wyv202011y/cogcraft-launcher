package app

// Dialogs 是系统对话框抽象：桌面外壳用 Wails 原生对话框实现并通过 SetDialogs 注入。
// nil（无窗口/测试环境）时相关 RPC 返回明确错误，而不是假装成功。
type Dialogs interface {
	// PickFolder 选一个目录；canceled=true 表示用户取消。
	PickFolder(title, start string) (path string, canceled bool, err error)
	// PickFiles 选文件；filters 是像 "*.zip" 这样的通配符列表，multi 表示是否多选。
	PickFiles(title, start string, filters []string, multi bool) (paths []string, canceled bool, err error)
	// SaveFile 另存为；canceled=true 表示用户取消。
	SaveFile(title, start, filename string) (path string, canceled bool, err error)
}

// SetDialogs 由外壳注入原生对话框实现。
func (a *App) SetDialogs(d Dialogs) {
	a.mu.Lock()
	a.dialogs = d
	a.mu.Unlock()
}

func (a *App) dialog() Dialogs {
	a.mu.RLock()
	d := a.dialogs
	a.mu.RUnlock()
	return d
}
