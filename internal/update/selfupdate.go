// 自更新的安装环节：preflight、解压校验、接手脚本（sh/bat）、失败回滚。
// 对应 1.x engine/selfupdate.py。
//
// 核心难点两件事（与 1.x 相同）：
//  1. 进程不能替换自己（Windows 会锁正在运行的 exe）→ 外部脚本接手 + 主进程先退出；
//  2. 换坏了要留退路 → 旧目录只改名不删，新版本起不来就换回去。
package update

import (
	"archive/zip"
	"context"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"runtime"
	"strings"
	"time"
	"unicode/utf16"
)

const (
	MAC_BUNDLE_NAME = "cogcraft.app"
	WIN_EXE_NAME    = "cogcraft.exe"
	// WaitExitSec 脚本等旧进程消失的上限（秒）。
	WaitExitSec = 60
)

// ── 环境判定 ──

// InstallRoot 当前启动器的「整体替换单元」绝对路径；不在正式安装包里返回空串。
//
// macOS: .../cogcraft.app
// Windows: 含 cogcraft.exe 的那一层目录
// Linux:   不做自更新
func InstallRoot() string {
	exe, err := os.Executable()
	if err != nil {
		return ""
	}
	if real, e := filepath.EvalSymlinks(exe); e == nil {
		exe = real
	}
	switch runtime.GOOS {
	case "windows":
		if !strings.EqualFold(filepath.Base(exe), WIN_EXE_NAME) {
			return ""
		}
		return filepath.Dir(exe)
	case "darwin":
		p := exe
		for i := 0; i < 6; i++ {
			parent := filepath.Dir(p)
			if parent == p {
				break
			}
			p = parent
			if strings.HasSuffix(strings.ToLower(p), ".app") {
				return p
			}
		}
		return ""
	}
	return ""
}

func exeInside(unit string) string {
	if runtime.GOOS == "darwin" {
		return filepath.Join(unit, "Contents", "MacOS", "cogcraft")
	}
	return filepath.Join(unit, WIN_EXE_NAME)
}

// StagingPath 新包解压位置（与替换单元同级目录 → 保证同卷）。
func StagingPath(root string) string {
	return filepath.Join(filepath.Dir(root), ".cogcraft-update", filepath.Base(root))
}

// BackupPath 旧版本备份位置（同级改名是瞬时的）。
func BackupPath(root string) string {
	return filepath.Join(filepath.Dir(root), ".cogcraft-old", filepath.Base(root))
}

// DownloadDir 更新包下载位置（不与 staging 混在一起：staging 每次解压前会清空）。
func DownloadDir(root string) string {
	return filepath.Join(filepath.Dir(root), ".cogcraft-dl")
}

// Preflight 安装前的可行性检查结果。
type Capability struct {
	OK       bool
	Reason   string
	Root     string
	Staged   string
	Backup   string
	Frozen   bool
	Platform string
}

// Preflight 用当前进程所在安装目录做可行性检查。
func Preflight() Capability { return PreflightAt(InstallRoot()) }

// PreflightAt 对指定替换单元做可行性检查（测试/排障用）。
func PreflightAt(root string) Capability {
	out := Capability{Platform: runtime.GOOS, Frozen: root != ""}
	if root == "" {
		out.Reason = "当前是开发模式运行，自动更新只在正式安装包里可用"
		return out
	}
	out.Root = root
	if fi, err := os.Stat(root); err != nil || !fi.IsDir() {
		out.Reason = "找不到启动器所在的安装目录"
		return out
	}
	exe := exeInside(root)
	fi, err := os.Stat(exe)
	if err != nil {
		out.Reason = "启动器目录结构异常（找不到可执行文件）"
		return out
	}
	if runtime.GOOS != "windows" && fi.Mode()&0o111 == 0 {
		out.Reason = "启动器目录结构异常（可执行文件没有执行权限）"
		return out
	}
	parent := filepath.Dir(root)
	if !writable(parent) {
		out.Reason = fmt.Sprintf("没有写入权限：%s 不可写。如果启动器还在下载的 dmg/压缩包里，请先拖进「应用程序」文件夹", parent)
		return out
	}
	out.Staged = StagingPath(root)
	out.Backup = BackupPath(root)
	// 同卷检查：跨卷 mv 不是原子操作，中途断电会两边都不完整。
	// staging 的父目录此刻可能还不存在 → 用最近的已存在祖先探测。
	probe := filepath.Dir(out.Staged)
	for probe != "" && !exists(probe) {
		next := filepath.Dir(probe)
		if next == probe {
			break
		}
		probe = next
	}
	if probe == "" || !sameVolume(parent, probe) {
		out.Reason = "临时目录与启动器不在同一磁盘，拒绝自动更新（请手动下载）"
		return out
	}
	out.OK = true
	return out
}

func writable(dir string) bool {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return false
	}
	probe := filepath.Join(dir, ".cogcraft-write-probe")
	if err := os.WriteFile(probe, []byte("1"), 0o644); err != nil {
		return false
	}
	_ = os.Remove(probe)
	return true
}

func exists(p string) bool {
	_, err := os.Stat(p)
	return err == nil
}

func within(root, target string) bool {
	root = filepath.Clean(root)
	target = filepath.Clean(target)
	if target == root {
		return true
	}
	return strings.HasPrefix(target, root+string(os.PathSeparator))
}

// ── 解压与校验 ──

// Unpack 解压更新包到 staging，校验结构，返回新替换单元路径（失败会清掉半成品）。
func Unpack(zipPath, root string) (string, error) {
	staged := StagingPath(root)
	work := filepath.Dir(staged)
	_ = os.RemoveAll(work)
	if err := os.MkdirAll(work, 0o755); err != nil {
		return "", err
	}
	zr, err := zip.OpenReader(zipPath)
	if err != nil {
		_ = os.RemoveAll(work)
		return "", fmt.Errorf("打不开更新包：%w", err)
	}
	defer zr.Close()

	tops := map[string]bool{}
	for _, f := range zr.File {
		name := strings.TrimLeft(filepath.ToSlash(f.Name), "/")
		if name == "" {
			continue
		}
		tops[strings.SplitN(name, "/", 2)[0]] = true
	}
	if len(tops) != 1 {
		_ = os.RemoveAll(work)
		keys := make([]string, 0, len(tops))
		for k := range tops {
			keys = append(keys, k)
		}
		return "", fmt.Errorf("更新包结构异常：顶层目录不唯一（%v）", keys)
	}
	for _, f := range zr.File {
		if err := extractOne(f, work); err != nil {
			_ = os.RemoveAll(work)
			return "", fmt.Errorf("解压更新包失败：%w", err)
		}
	}
	var top string
	for k := range tops {
		top = k
	}
	extracted := filepath.Join(work, top)
	if fi, err := os.Stat(extracted); err != nil || !fi.IsDir() {
		_ = os.RemoveAll(work)
		return "", errors.New("更新包解压后找不到顶层目录")
	}

	wantExe := exeInside(extracted)
	if _, err := os.Stat(wantExe); err != nil {
		_ = os.RemoveAll(work)
		rel, rerr := filepath.Rel(extracted, wantExe)
		if rerr != nil {
			rel = wantExe
		}
		return "", fmt.Errorf("更新包结构不对：缺少 %s", filepath.ToSlash(rel))
	}
	if runtime.GOOS != "windows" {
		fi, _ := os.Stat(wantExe)
		if fi == nil || fi.Mode()&0o111 == 0 {
			if fi != nil {
				_ = os.Chmod(wantExe, fi.Mode()|0o111)
			}
			if fi2, e2 := os.Stat(wantExe); e2 != nil || fi2.Mode()&0o111 == 0 {
				_ = os.RemoveAll(work)
				return "", errors.New("更新包内的主程序没有可执行权限，拒绝安装")
			}
		}
	}

	// 名字对不上（比如 win 包里叫别的目录名）就改成当前单元的名字，脚本里用的是固定名字
	if filepath.Base(extracted) != filepath.Base(root) {
		target := filepath.Join(work, filepath.Base(root))
		if exists(target) {
			_ = os.RemoveAll(target)
		}
		if err := os.Rename(extracted, target); err != nil {
			_ = os.RemoveAll(work)
			return "", err
		}
		extracted = target
	}
	return extracted, nil
}

// extractOne 按条目解压，还原 Unix 权限位与符号链接（zip 的 extractall 会丢权限位、把链接当文件）。
func extractOne(f *zip.File, destRoot string) error {
	name := strings.TrimLeft(filepath.ToSlash(f.Name), "/")
	if name == "" {
		return nil
	}
	clean := path.Clean(name)
	if clean == "." || clean == ".." || strings.HasPrefix(clean, "../") {
		return fmt.Errorf("非法路径：%s", f.Name)
	}
	target := filepath.Join(destRoot, filepath.FromSlash(clean))
	if !within(destRoot, target) {
		return fmt.Errorf("非法路径：%s", f.Name)
	}
	mode := f.Mode()
	if f.FileInfo().IsDir() {
		return os.MkdirAll(target, 0o755)
	}
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return err
	}
	rc, err := f.Open()
	if err != nil {
		return err
	}
	defer rc.Close()
	if mode&os.ModeSymlink != 0 {
		buf := make([]byte, 4096)
		n, _ := io.ReadFull(rc, buf)
		link := string(buf[:n])
		if link == "" {
			return nil
		}
		_ = os.Remove(target)
		if err := os.Symlink(link, target); err != nil {
			return nil // Windows 上建不了符号链接：跳过，别让整个更新失败
		}
		return nil
	}
	out, err := os.OpenFile(target, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, io.LimitReader(rc, 8<<30)); err != nil {
		out.Close()
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	if perm := mode.Perm(); perm != 0 {
		_ = os.Chmod(target, perm)
	}
	return nil
}

// ── 接手脚本 ──

const bashTmpl = `#!/bin/bash
# 由 cogcraft 启动器自动生成，唯一职责：等旧进程退出 → 换目录 → 搬用户数据 → 告诉玩家重新打开。
# 不自动拉起新版：macOS 的 open/Gatekeeper/签名没法在真机外验证，宁可少做一步，
# 玩家看到系统对话框自己点开。备份留着，下次新版启动成功时由 cleanup_leftovers() 清。
# 不用 set -e：任何一步失败都必须走到回滚，而不是直接退出。
set -u
LOG=__LOG__
TARGET=__TARGET__
NEW=__NEW__
BAK=__BAK__
PID=__PID__
APP=__APP__

mkdir -p "$(dirname "$LOG")"
exec >> "$LOG" 2>&1
echo "=== $(date '+%F %T') 开始自更新 → $APP ==="

notify() {
  if command -v osascript >/dev/null 2>&1; then
    osascript -e "display dialog \"$1\" with title \"CogCraft 更新\" buttons {\"好\"} default button 1" >/dev/null 2>&1 || true
  else
    echo "通知：$1"
  fi
}

# 1) 等旧进程真的退出（按 PID；排除僵尸 Z 状态，否则 kill -0 会把僵尸当活着）
alive() {
  kill -0 "$PID" 2>/dev/null || return 1
  case "$(ps -o stat= -p "$PID" 2>/dev/null | tr -d ' ')" in
    Z*) return 1 ;;
  esac
  return 0
}
i=0
while [ $i -lt __WAIT_EXIT__ ]; do
  alive || break
  sleep 1
  i=$((i + 1))
done
if alive; then
  echo "旧进程 __WAIT_EXIT__ 秒还没退出，放弃本次更新（文件未动）"
  exit 1
fi
echo "旧进程已退出"

# 2) 旧版本改名当备份
rm -rf "$BAK"
mkdir -p "$(dirname "$BAK")"
if ! mv "$TARGET" "$BAK"; then
  echo "备份旧版本失败，中止（启动器未改动）"
  exit 1
fi

rollback() {
  # 数据已经从旧备份搬进新目录了的话先搬回备份，否则下面 rm -rf 会把用户数据一起删掉
  __KEEP_RESTORE__
  rm -rf "$TARGET"
  if mv "$BAK" "$TARGET"; then
    echo "已回滚到旧版本"
  else
    echo "回滚失败！旧版本还在 $BAK，手动改名回来即可"
  fi
  notify "$1"
  exit 1
}

# 3) 新版就位
if ! mv "$NEW" "$TARGET"; then
  echo "新版就位失败，回滚"
  rollback "CogCraft 更新未完成，已恢复到旧版本。请重新打开应用。"
fi

# 3.2) 去掉下载带来的隔离属性，否则 Gatekeeper 会拦成「无法验证开发者」
command -v xattr >/dev/null 2>&1 && xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null

# 3.5) macOS 的数据（设置/证书/资源）存在 app 内部，换包时必须跟着搬
__KEEP_BLOCK__
if [ "${KEEP_FAIL:-0}" != 0 ]; then
  echo "用户数据迁移失败，回滚（备份里数据完好）"
  rollback "CogCraft 更新未完成，已恢复到旧版本。请重新打开应用。"
fi

# 4) 不自动拉起新版：告诉玩家自己重新打开
echo "更新成功（$APP 已就位），等待用户重新打开；备份留待下次启动清理"
notify "CogCraft 已更新到 $APP。请重新打开应用。"
exit 0
`

const batTmpl = `@echo off
rem 由 cogcraft 启动器自动生成，唯一职责：等旧进程退出 → 换目录 → 弹框让玩家自己重新打开。
rem 对齐 macOS 那套已跑稳的流程：不自动拉起新版、不等启动标记、不自动回滚。
rem 备份留到下次启动由 cleanup_leftovers() 清（新版万一起不来，回滚点还在）。
setlocal
set "LOG=__LOG__"
set "TARGET=__TARGET__"
set "NEW=__NEW__"
set "BAK=__BAK__"
set "PID=__PID__"
set "EXE=__EXE__"

if not exist "__LOGDIR__" mkdir "__LOGDIR__"
echo === %DATE% %TIME% 开始自更新 >> "%LOG%"

rem 1) 等旧进程退出。按 PID 精确等，不用 imagename
set /a i=0
:wait_exit
tasklist /FI "PID eq %PID%" /NH 2>nul | find "%PID%" >nul
if errorlevel 1 goto exited
set /a i+=1
if %i% GEQ __WAIT_EXIT__ goto timeout
ping -n 2 127.0.0.1 >nul 2>&1
goto wait_exit

:timeout
echo 旧进程 __WAIT_EXIT__ 秒还没退出，放弃本次更新（文件未动） >> "%LOG%"
exit /b 1

:exited
echo 旧进程已退出 >> "%LOG%"

rem 2) 旧版本改名当备份
if exist "%BAK%" rmdir /s /q "%BAK%"
if not exist "__BAKDIR__" mkdir "__BAKDIR__"
move "%TARGET%" "%BAK%" >nul 2>&1
if errorlevel 1 goto bak_fail

rem 3) 新版就位
move "%NEW%" "%TARGET%" >nul 2>&1
if errorlevel 1 goto rollback

rem 3.5) Windows 不搬数据：用户数据在 %APPDATA%\cogcraft，不在安装目录里

rem 4) 不自动拉起新版：弹框告诉玩家自己重新打开
echo 更新成功（已就位），等待用户重新打开；备份留待下次启动清理 >> "%LOG%"
__NOTIFY_OK__
exit /b 0

:bak_fail
echo 备份旧版本失败，中止（启动器未改动） >> "%LOG%"
exit /b 1

:rollback
echo 新版就位失败，回滚 >> "%LOG%"
rem 回滚前先确认没有在跑的 cogcraft.exe —— 有进程占着就删不干净
tasklist /FI "IMAGENAME eq %EXE%" /NH 2>nul | find /I "%EXE%" >nul
if not errorlevel 1 goto rollback_abandon
if exist "%TARGET%" rmdir /s /q "%TARGET%" >nul 2>&1
if exist "%TARGET%" goto rollback_fail
move "%BAK%" "%TARGET%" >nul 2>&1
if errorlevel 1 goto rollback_fail
if not exist "%TARGET%\%EXE%" goto rollback_fail
__NOTIFY_FAIL__
exit /b 1

:rollback_abandon
echo 新版进程仍在运行，放弃回滚（目录未动） >> "%LOG%"
exit /b 1

:rollback_fail
echo 回滚未能完成（目录可能被占用），旧版备份留在 "%BAK%" >> "%LOG%"
exit /b 1
`

// bashQuote 单引号转义（路径里可能有空格、括号、中文）。
func bashQuote(p string) string {
	return "'" + strings.ReplaceAll(p, "'", `'"'"'`) + "'"
}

// winQuote bat 双引号里的值：% 转义掉，去掉双引号。
func winQuote(p string) string {
	p = strings.ReplaceAll(p, "%", "%%")
	return strings.ReplaceAll(p, `"`, "")
}

// winNotify 用 PowerShell 的 WPF MessageBox 弹框，整条命令 base64（UTF-16LE）传：
// .bat 是 UTF-8，直接写中文会被 cmd 按 936 代码页解出乱码。
func winNotify(text, title string) string {
	safe := strings.ReplaceAll(text, "'", "''")
	safe = strings.ReplaceAll(safe, "\r", "")
	safe = strings.ReplaceAll(safe, "\n", " ")
	ps := fmt.Sprintf("Add-Type -AssemblyName PresentationFramework; [System.Windows.MessageBox]::Show('%s','%s') | Out-Null", safe, title)
	u := utf16.Encode([]rune(ps))
	b := make([]byte, len(u)*2)
	for i, v := range u {
		binary.LittleEndian.PutUint16(b[i*2:], v)
	}
	return "powershell -NoProfile -NonInteractive -Sta -EncodedCommand " + base64.StdEncoding.EncodeToString(b) + " >nul 2>&1"
}

// KeepDirsFor 换包时要跟着搬的用户数据目录（相对替换单元），从运行时真实路径反推，不写死。
// 只对 macOS 有意义（Windows 数据在 %APPDATA%，不在安装目录里）。
func KeepDirsFor(root, dataDir string) []string {
	if dataDir != "" && root != "" {
		rr, e1 := filepath.EvalSymlinks(root)
		dr, e2 := filepath.EvalSymlinks(dataDir)
		if e1 != nil {
			rr = root
		}
		if e2 != nil {
			dr = dataDir
		}
		if rel, err := filepath.Rel(rr, dr); err == nil {
			rel = filepath.ToSlash(rel)
			if rel != "." && rel != "" && !strings.HasPrefix(rel, "../") && rel != ".." {
				return []string{rel}
			}
		}
	}
	// 兜底用 2.0 自己的数据目录：路径反推失败也绝不能把数据留在备份里被下一次启动清掉。
	// （1.x 的 Contents/Frameworks/data 只在 1.x→2.0 升级那一次出现过，2.0 数据固定在 MacOS/data）
	return []string{"Contents/MacOS/data"}
}

// BuildScript 生成接手脚本，返回 (脚本路径, 启动它的命令行)。
// pid 传当前进程 PID；stateDir 放 update.log（必须在 app 外面，macOS 换包时会被搬走）。
func BuildScript(root, stateDir, version string, pid int, keepDirs []string) (string, []string, error) {
	if root == "" {
		return "", nil, errors.New("找不到启动器所在的安装目录")
	}
	staged := StagingPath(root)
	backup := BackupPath(root)
	if pid <= 0 {
		pid = os.Getpid()
	}
	logPath := filepath.Join(stateDir, "update.log")
	if err := os.MkdirAll(stateDir, 0o755); err != nil {
		return "", nil, err
	}
	workDir := filepath.Dir(staged)
	if err := os.MkdirAll(workDir, 0o755); err != nil {
		return "", nil, err
	}

	if runtime.GOOS == "darwin" {
		keepBlock := "KEEP_FAIL=0\n"
		keepRestore := ""
		for _, rel := range keepDirs {
			r := filepath.ToSlash(rel)
			keepBlock += fmt.Sprintf(`if [ -d "$BAK/%s" ]; then
  rm -rf "$TARGET/%s"
  mkdir -p "$(dirname "$TARGET/%s")"
  if mv "$BAK/%s" "$TARGET/%s"; then echo "用户数据已跟着搬到新版：%s";
  else echo "用户数据迁移失败：%s"; KEEP_FAIL=1; fi
fi
`, r, r, r, r, r, r, r)
			keepRestore += fmt.Sprintf(`if [ -d "$TARGET/%s" ] && [ ! -d "$BAK/%s" ]; then
  mkdir -p "$(dirname "$BAK/%s")"
  mv "$TARGET/%s" "$BAK/%s" 2>/dev/null || true
fi
`, r, r, r, r, r)
		}
		body := bashTmpl
		reps := [][2]string{
			{"__LOG__", bashQuote(logPath)},
			{"__TARGET__", bashQuote(root)},
			{"__NEW__", bashQuote(staged)},
			{"__BAK__", bashQuote(backup)},
			{"__PID__", fmt.Sprintf("%d", pid)},
			{"__APP__", bashQuote(version)},
			{"__WAIT_EXIT__", fmt.Sprintf("%d", WaitExitSec)},
			{"__KEEP_BLOCK__", keepBlock},
			{"__KEEP_RESTORE__", keepRestore},
		}
		for _, kv := range reps {
			body = strings.ReplaceAll(body, kv[0], kv[1])
		}
		path := filepath.Join(workDir, "update.sh")
		if err := os.WriteFile(path, []byte(body), 0o755); err != nil {
			return "", nil, err
		}
		return path, []string{"/bin/bash", path}, nil
	}

	logDir := filepath.Dir(logPath)
	bakDir := filepath.Dir(backup)
	app := version
	if app == "" {
		app = "新版本"
	}
	body := batTmpl
	reps := [][2]string{
		{"__LOG__", winQuote(logPath)},
		{"__LOGDIR__", winQuote(logDir)},
		{"__TARGET__", winQuote(root)},
		{"__NEW__", winQuote(staged)},
		{"__BAK__", winQuote(backup)},
		{"__BAKDIR__", winQuote(bakDir)},
		{"__PID__", fmt.Sprintf("%d", pid)},
		{"__EXE__", WIN_EXE_NAME},
		{"__WAIT_EXIT__", fmt.Sprintf("%d", WaitExitSec)},
		{"__NOTIFY_OK__", winNotify("CogCraft 已更新到 "+app+"。请重新打开应用。", "CogCraft 更新")},
		{"__NOTIFY_FAIL__", winNotify("CogCraft 更新未完成，已恢复到旧版本。请重新打开应用。", "CogCraft 更新")},
	}
	for _, kv := range reps {
		body = strings.ReplaceAll(body, kv[0], kv[1])
	}
	body = strings.ReplaceAll(body, "\r\n", "\n")
	body = strings.ReplaceAll(body, "\n", "\r\n")
	path := filepath.Join(workDir, "update.bat")
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		return "", nil, err
	}
	return path, []string{"cmd", "/c", path}, nil
}

// SpawnScript 把接手脚本拉起来，和当前进程彻底脱钩（平台差异在 spawn_*.go）。
func SpawnScript(script string, argv []string) error {
	if len(argv) == 0 {
		return errors.New("更新脚本命令为空")
	}
	// 用 Background：脚本必须活过当前进程（CommandContext 的 ctx 取消会杀掉子进程）
	return spawnDetached(context.Background(), argv, filepath.Dir(script))
}

// ── 启动时收拾残局 ──

// CleanupLeftovers 清理上一次更新留下的临时/备份/下载目录，返回被删掉的路径列表。
func CleanupLeftovers(root string) []string {
	if root == "" {
		root = InstallRoot()
	}
	if root == "" {
		return nil
	}
	var gone []string
	for _, p := range []string{filepath.Dir(StagingPath(root)), filepath.Dir(BackupPath(root)), DownloadDir(root)} {
		if fi, err := os.Stat(p); err != nil || !fi.IsDir() {
			continue
		}
		before := countFiles(p)
		_ = os.RemoveAll(p)
		if _, err := os.Stat(p); err != nil {
			gone = append(gone, fmt.Sprintf("%s（%d 个文件）", p, before))
		}
	}
	return gone
}

func countFiles(root string) int {
	n := 0
	_ = filepath.WalkDir(root, func(_ string, d os.DirEntry, err error) error {
		if err == nil && !d.IsDir() {
			n++
		}
		return nil
	})
	return n
}

// 保留 time 引用（BuildScript 的日志格式由脚本自己写；时间戳在别处用）
var _ = time.Now
