// Package store 管数据目录、设置文件、Java 定位与「资源目录」归一（Go 版 app.py 的路径与设置段）。
package store

import (
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
)

const AppName = "cogcraft"

// GameDirLeaves 资源目录的落点规则：玩家选的是一个普通文件夹，实际资源放在它下面的 cogcraft-client/；
// 已经叫 client / cogcraft-client 的目录就直接用，免得出现 client/cogcraft-client 这种套娃。
var GameDirLeaves = []string{"client", "cogcraft-client"}

var (
	hereDir  string
	dataDir  string
	dataOnce sync.Once
)

// Init 记下程序自身所在目录（决定 bundled java、macOS .app 内数据目录等）。
func Init(here string) {
	hereDir = here
}

// Here 程序所在目录（找不到时返回 "."）。
func Here() string {
	if hereDir == "" {
		if exe, err := os.Executable(); err == nil {
			hereDir = filepath.Dir(exe)
		} else {
			hereDir = "."
		}
	}
	return hereDir
}

// UserDataDir 用户目录下的数据位置（老位置：Windows %APPDATA%\cogcraft，macOS
// ~/Library/Application Support/cogcraft，Linux ~/.config/cogcraft）。
func UserDataDir() string {
	switch runtime.GOOS {
	case "windows":
		base := os.Getenv("APPDATA")
		if base == "" {
			base, _ = os.UserHomeDir()
		}
		return filepath.Join(base, AppName)
	case "darwin":
		h, _ := os.UserHomeDir()
		return filepath.Join(h, "Library", "Application Support", AppName)
	default:
		base := os.Getenv("XDG_CONFIG_HOME")
		if base == "" {
			h, _ := os.UserHomeDir()
			base = filepath.Join(h, ".config")
		}
		return filepath.Join(base, AppName)
	}
}

// BundledDataDir macOS：数据放进 .app 自己里面（把 app 拖进废纸篓就一并清干净）。
func BundledDataDir() string {
	if runtime.GOOS != "darwin" {
		return ""
	}
	return filepath.Join(Here(), "data")
}

// Writable 真写一个探针文件再删掉 —— os.access 在只读挂载/沙箱下会骗人。
func Writable(dir string) bool {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return false
	}
	probe := filepath.Join(dir, ".write_probe")
	if err := os.WriteFile(probe, []byte("1"), 0o644); err != nil {
		return false
	}
	_ = os.Remove(probe)
	return true
}

// adoptLegacyBundleData macOS：1.x 的数据在 <app>/Contents/Frameworks/data（PyInstaller 6 的
// _MEIPASS），2.0 的数据目录是 <app>/Contents/MacOS/data（Here()/data）。1.x 自更新换上 2.0 包后
// 旧数据仍留在 Contents/Frameworks/data（或被漏在 .cogcraft-old 备份里）—— 若当前数据目录是空的，
// 就先把旧数据搬过来，否则玩家设置/游戏文件看起来全丢了。对应 1.x selfupdate.adopt_legacy_data 的 2.0 版。
func adoptLegacyBundleData(dst string) {
	if runtime.GOOS != "darwin" {
		return
	}
	empty := func(d string) bool {
		fi, err := os.Stat(d)
		if err != nil || !fi.IsDir() {
			return true
		}
		f, err := os.Open(d)
		if err != nil {
			return true
		}
		defer f.Close()
		names, _ := f.Readdirnames(1)
		return len(names) == 0
	}
	if !empty(dst) {
		return
	}
	appRoot := filepath.Join(Here(), "..", "..") // Contents/MacOS → Contents → <app>.app
	cands := []string{
		filepath.Join(Here(), "..", "Frameworks", "data"),
		filepath.Join(Here(), "..", "Resources", "data"),
		filepath.Join(appRoot, "..", ".cogcraft-old", filepath.Base(appRoot), "Contents", "Frameworks", "data"),
		filepath.Join(appRoot, "..", ".cogcraft-old", filepath.Base(appRoot), "Contents", "Resources", "data"),
	}
	for _, c := range cands {
		if empty(c) {
			continue
		}
		if err := os.MkdirAll(filepath.Dir(dst), 0o755); err == nil {
			_ = os.RemoveAll(dst) // 空壳目录，腾位置
			if err := os.Rename(c, dst); err == nil {
				return
			}
		}
	}
}

// DataDir 数据目录：COGCRAFT_DATA_DIR 强制 → .app 内部 → 用户目录。
func DataDir() string {
	dataOnce.Do(func() {
		if forced := strings.TrimSpace(os.Getenv("COGCRAFT_DATA_DIR")); forced != "" {
			dataDir = forced
			return
		}
		if cand := BundledDataDir(); cand != "" {
			adoptLegacyBundleData(cand)
			if Writable(cand) {
				dataDir = cand
				return
			}
		}
		dataDir = UserDataDir()
	})
	return dataDir
}

// InBundle 数据是否落在 .app 内部。
func InBundle() bool {
	d := BundledDataDir()
	return d != "" && filepath.Clean(DataDir()) == filepath.Clean(d)
}

// ── 路径归一 ──

// FixDriveRelative `D:` / `D:cogcraft-client` → `D:\...`（Windows 的「盘符相对路径」语义，
// 不补会跟着进程 cwd 飘，1.2.43 踩过：Unknown module: cpw.mods.securejarhandler）。
func FixDriveRelative(p string) string {
	return FixDriveRelativeWith(p, string(os.PathSeparator))
}

// FixDriveRelativeWith 指定分隔符的版本（便于在 Linux/mac 上单测 Windows 路径）。
func FixDriveRelativeWith(p, sep string) string {
	if len(p) >= 2 && p[1] == ':' && (len(p) == 2 || (p[2] != '\\' && p[2] != '/')) {
		return p[:2] + sep + strings.TrimLeft(p[2:], "\\/")
	}
	return p
}

// TargetGameDir 只做字符串归一，不碰文件系统。
func TargetGameDir(sel string) string {
	return TargetGameDirWith(sel, string(os.PathSeparator))
}

// TargetGameDirWith 指定分隔符版本。
func TargetGameDirWith(sel, sep string) string {
	s := strings.TrimSpace(sel)
	s = strings.Trim(s, "\"")
	s = strings.TrimSpace(s)
	s = strings.ReplaceAll(s, "/", sep)
	s = strings.ReplaceAll(s, "\\", sep)
	s = FixDriveRelativeWith(s, sep)
	s = strings.TrimRight(s, sep)
	if len(s) == 2 && s[1] == ':' {
		s += sep
	}
	if s == "" {
		return ""
	}
	trimmed := strings.TrimRight(s, sep)
	parts := strings.Split(trimmed, sep)
	leaf := strings.ToLower(parts[len(parts)-1])
	for _, l := range GameDirLeaves {
		if leaf == l {
			return s
		}
	}
	return trimmed + sep + "cogcraft-client"
}

// ── Java 定位 ──

// BundledJava 随包携带的 64 位 Java（runtime/bin 或 jre/bin）。
// macOS 的 .app 里 JRE 放在 Contents/Resources/（放 Contents/MacOS 会挡住 ad-hoc 签名），
// 所以 macOS 多查一个 ../Resources。
func BundledJava() string {
	exe := "java"
	if runtime.GOOS == "windows" {
		exe = "java.exe"
	}
	bases := []string{Here()}
	if runtime.GOOS == "darwin" {
		bases = append(bases, filepath.Join(Here(), "..", "Resources"))
	}
	for _, base := range bases {
		for _, rel := range []string{filepath.Join("runtime", "bin", exe), filepath.Join("jre", "bin", exe)} {
			p := filepath.Join(base, rel)
			if _, err := os.Stat(p); err == nil {
				return p
			}
		}
	}
	return ""
}

// FindJava 按优先级找 Java：用户指定 → 随包内置 → JAVA_HOME → PATH。
func FindJava(configured string) (string, error) {
	if b := BundledJava(); b != "" {
		ensureExec(b)
	}
	var cands []string
	if configured != "" {
		cands = append(cands, configured)
	}
	if b := BundledJava(); b != "" {
		cands = append(cands, b)
	}
	if jh := strings.TrimSpace(os.Getenv("JAVA_HOME")); jh != "" {
		exe := "java"
		if runtime.GOOS == "windows" {
			exe = "java.exe"
		}
		cands = append(cands, filepath.Join(jh, "bin", exe))
	}
	for _, c := range cands {
		if c == "" {
			continue
		}
		if _, err := os.Stat(c); err == nil {
			return c, nil
		}
	}
	if p, err := exec.LookPath("java"); err == nil {
		return p, nil
	}
	return "", errors.New("未找到 Java 运行时，请重新安装启动器")
}

func ensureExec(path string) {
	if path == "" || runtime.GOOS == "windows" {
		return
	}
	fi, err := os.Stat(path)
	if err != nil {
		return
	}
	if fi.Mode()&0o111 != 0o111 {
		_ = os.Chmod(path, fi.Mode()|0o111)
	}
}

// ── 设置 ──

// Settings 是 settings.json 的全量字段；未知字段原样保留（Extra）。
type Settings struct {
	Variant        *string `json:"variant"`
	MemoryMB       *int    `json:"memory_mb"`
	PlayerName     string  `json:"player_name"`
	PlayerNameSet  bool    `json:"player_name_set"`
	JavaPath       *string `json:"java_path"`
	GameDir        *string `json:"game_dir"`
	AutoJoin       bool    `json:"auto_join"`
	Windowed       bool    `json:"windowed"`
	Onboarded      bool    `json:"onboarded"`
	ServerAddress  string  `json:"server_address"`
	Mode           string  `json:"mode"`
	Tier           string  `json:"tier"`
	TierAt         int64   `json:"tier_at"`
	AutoTestOptOut bool    `json:"auto_test_opt_out"`
	LaunchCount    int     `json:"launch_count"`
	DonatePrompted bool    `json:"donate_prompted"`

	// 硬件探测缓存（12 小时，换配件自动失效）/ 性能实测缓存 / 1% low 后下次启动提优先级
	HwCache           json.RawMessage `json:"hw_cache,omitempty"`
	Bench             json.RawMessage `json:"bench,omitempty"`
	BoostPriorityNext bool            `json:"boost_priority_next,omitempty"`

	Extra map[string]json.RawMessage `json:"-"`
}

var knownSettingKeys = map[string]bool{
	"variant": true, "memory_mb": true, "player_name": true, "player_name_set": true,
	"java_path": true, "game_dir": true, "auto_join": true, "windowed": true,
	"onboarded": true, "server_address": true, "mode": true, "tier": true,
	"tier_at": true, "auto_test_opt_out": true, "launch_count": true, "donate_prompted": true,
	"hw_cache": true, "bench": true, "boost_priority_next": true,
}

// DefaultSettings 全新安装的默认值。
func DefaultSettings() *Settings {
	return &Settings{AutoJoin: true, Windowed: true, Mode: "normal", Tier: "normal"}
}

// UnmarshalJSON 按「先铺默认值、再覆盖出现过的字段」的语义填 Settings，并收下未知字段。
func (s *Settings) UnmarshalJSON(b []byte) error {
	type alias Settings
	var m map[string]json.RawMessage
	if err := json.Unmarshal(b, &m); err != nil {
		return err
	}
	tmp := alias(*s)
	if err := json.Unmarshal(b, &tmp); err != nil {
		return err
	}
	*s = Settings(tmp)
	ex := map[string]json.RawMessage{}
	for k, v := range m {
		if !knownSettingKeys[k] {
			ex[k] = v
		}
	}
	s.Extra = ex
	return nil
}

// MarshalJSON 未知字段原样写回。
func (s Settings) MarshalJSON() ([]byte, error) {
	type alias Settings
	b, err := json.Marshal(alias(s))
	if err != nil {
		return nil, err
	}
	if len(s.Extra) == 0 {
		return b, nil
	}
	var m map[string]json.RawMessage
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, err
	}
	for k, v := range s.Extra {
		if _, exists := m[k]; !exists {
			m[k] = v
		}
	}
	return json.Marshal(m)
}

// SettingsPath 设置文件路径。
func SettingsPath(dataDir string) string {
	return filepath.Join(dataDir, "settings.json")
}

// LoadSettings 读 settings.json：缺省补默认、旧数据目录自愈、玩家名兜底。
func LoadSettings(dataDir string) *Settings {
	st := DefaultSettings()
	p := SettingsPath(dataDir)
	if b, err := os.ReadFile(p); err == nil {
		_ = json.Unmarshal(b, st) // 坏了就用默认值，绝不拦住启动
	}
	legacyDefault := filepath.Join(UserDataDir(), "client")
	newDefault := filepath.Join(dataDir, "client")
	if st.GameDir == nil || *st.GameDir == "" {
		st.GameDir = &newDefault
	} else if filepath.Clean(newDefault) != filepath.Clean(legacyDefault) &&
		filepath.Clean(*st.GameDir) == filepath.Clean(legacyDefault) && !isDir(legacyDefault) {
		// 老目录已经成功搬进 .app 了，持久化的旧路径要跟着改
		st.GameDir = &newDefault
	}
	if st.PlayerName == "" {
		name := os.Getenv("USERNAME")
		if name == "" {
			name = os.Getenv("USER")
		}
		if name == "" {
			name = "Player"
		}
		st.PlayerName = name
	}
	if st.Mode == "" {
		st.Mode = "normal"
	}
	if st.Tier == "" {
		st.Tier = "normal"
	}
	return st
}

// SaveSettings 落盘 settings.json（临时文件 + 改名，崩了不留半截）。
func SaveSettings(dataDir string, st *Settings) error {
	p := SettingsPath(dataDir)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		return err
	}
	b, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	tmp := p + ".tmp"
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, p)
}

func isDir(p string) bool {
	fi, err := os.Stat(p)
	return err == nil && fi.IsDir()
}
