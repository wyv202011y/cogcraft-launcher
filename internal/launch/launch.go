// Package launch 是启动命令生成器（Go 版 engine/launch.py）：
// 合并 vanilla 与 neoforge 两份 version json、按 rules 过滤库、展开参数、拼出 java 命令行。
package launch

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

// OSName 目标系统的 rule 名（windows / osx / linux）。
func OSName() string {
	switch runtime.GOOS {
	case "windows":
		return "windows"
	case "darwin":
		return "osx"
	default:
		return runtime.GOOS
	}
}

// MachineName platform.machine() 的等价物（rule 里 arch "x86" 用子串匹配它）。
func MachineName() string {
	if runtime.GOARCH == "amd64" {
		return "x86_64"
	}
	return runtime.GOARCH
}

// Rule 是 version json 里的一条 rules。
type Rule struct {
	Action   string          `json:"action"`
	OS       *RuleOS         `json:"os,omitempty"`
	Features map[string]bool `json:"features,omitempty"`
}

// RuleOS 是 rule 的 os 条件。
type RuleOS struct {
	Name    string `json:"name,omitempty"`
	Arch    string `json:"arch,omitempty"`
	Version string `json:"version,omitempty"`
}

// RuleAllows 按目标系统与 features 判断这条 rules 是否放行。
func RuleAllows(rules []Rule, osn string, features map[string]bool) bool {
	if len(rules) == 0 {
		return true
	}
	allowed := false
	machine := MachineName()
	for _, r := range rules {
		match := true
		if r.OS != nil {
			if r.OS.Name != "" && r.OS.Name != osn {
				match = false
			}
			if r.OS.Arch != "" && !strings.Contains(machine, r.OS.Arch) {
				match = false
			}
		}
		if match && len(r.Features) > 0 {
			for k, v := range r.Features {
				if features[k] != v {
					match = false
					break
				}
			}
		}
		if match {
			allowed = r.Action == "allow"
		}
	}
	return allowed
}

// MavenToPath group:artifact:version[:classifier][@ext] → 相对路径。
func MavenToPath(name string) string {
	ext := "jar"
	if i := strings.Index(name, "@"); i >= 0 {
		name, ext = name[:i], name[i+1:]
	}
	parts := strings.Split(name, ":")
	if len(parts) < 3 {
		return name
	}
	group, artifact, version := parts[0], parts[1], parts[2]
	classifier := ""
	if len(parts) > 3 {
		classifier = parts[3]
	}
	fn := artifact + "-" + version
	if classifier != "" {
		fn += "-" + classifier
	}
	fn += "." + ext
	return strings.Join(append(strings.Split(group, "."), artifact, version, fn), "/")
}

// Artifact 是库的 downloads.artifact。
type Artifact struct {
	Path string `json:"path"`
	URL  string `json:"url"`
	SHA1 string `json:"sha1"`
	Size int64  `json:"size"`
}

// Library 是 version json 里的一条库。
type Library struct {
	Name      string `json:"name"`
	Rules     []Rule `json:"rules"`
	Downloads struct {
		Artifact *Artifact `json:"artifact"`
	} `json:"downloads"`
}

// LibraryPath 库文件相对路径（优先 downloads.artifact.path，否则按 maven 坐标推）。
func LibraryPath(lib *Library) string {
	if lib.Downloads.Artifact != nil && lib.Downloads.Artifact.Path != "" {
		return lib.Downloads.Artifact.Path
	}
	return MavenToPath(lib.Name)
}

// Arg 是 game/jvm 参数列表里的一项：纯字符串，或 {rules, value}。
type Arg struct {
	Rules   []Rule
	Values  []string
	IsPlain bool // true = 本来就是纯字符串（不做整组丢弃语义）
}

// UnmarshalJSON 兼容字符串与对象两种形态。
func (a *Arg) UnmarshalJSON(b []byte) error {
	trim := strings.TrimSpace(string(b))
	if strings.HasPrefix(trim, "\"") {
		var s string
		if err := json.Unmarshal(b, &s); err != nil {
			return err
		}
		a.IsPlain = true
		a.Values = []string{s}
		return nil
	}
	var o struct {
		Rules []Rule        `json:"rules"`
		Value json.RawMessage `json:"value"`
	}
	if err := json.Unmarshal(b, &o); err != nil {
		return err
	}
	a.Rules = o.Rules
	v := strings.TrimSpace(string(o.Value))
	if v == "" || v == "null" {
		return nil
	}
	if strings.HasPrefix(v, "\"") {
		var s string
		if err := json.Unmarshal(o.Value, &s); err != nil {
			return err
		}
		a.Values = []string{s}
		return nil
	}
	if err := json.Unmarshal(o.Value, &a.Values); err != nil {
		return err
	}
	return nil
}

// AssetIndex 是 version json 的 assetIndex 段。
type AssetIndex struct {
	ID        string `json:"id"`
	SHA1      string `json:"sha1"`
	Size      int64  `json:"size"`
	TotalSize int64  `json:"totalSize"`
	URL       string `json:"url"`
}

// Version 是一份 version json（只取启动需要的字段）。
type Version struct {
	ID           string `json:"id"`
	MainClass    string `json:"mainClass"`
	InheritsFrom string `json:"inheritsFrom"`
	Libraries    []Library `json:"libraries"`
	Arguments    struct {
		Game []Arg `json:"game"`
		JVM  []Arg `json:"jvm"`
	} `json:"arguments"`
	Assets     string         `json:"assets"`
	AssetIndex *AssetIndex    `json:"assetIndex"`
	Downloads  map[string]json.RawMessage `json:"downloads"`
}

// Merged 是合并 inheritsFrom 链之后的结果。
type Merged struct {
	ID         string
	MainClass  string
	Libraries  []Library
	JVMArgs    []Arg
	GameArgs   []Arg
	Assets     string
	AssetIndex *AssetIndex
	Downloads  map[string]json.RawMessage
}

// LoadVersion 读 versions/<id>/<id>.json。
func LoadVersion(gameDir, versionID string) (*Version, error) {
	p := filepath.Join(gameDir, "versions", versionID, versionID+".json")
	b, err := os.ReadFile(p)
	if err != nil {
		return nil, fmt.Errorf("客户端组件缺失：%s（%s）。点「开始准备」会先补齐再启动", versionID, p)
	}
	var v Version
	if err := json.Unmarshal(b, &v); err != nil {
		return nil, fmt.Errorf("版本文件解析失败 %s：%w", p, err)
	}
	return &v, nil
}

// MergeVersions 递归合并 inheritsFrom；同 name 的库以子为准，参数父在前子在后。
func MergeVersions(gameDir, childID string) (*Merged, error) {
	child, err := LoadVersion(gameDir, childID)
	if err != nil {
		return nil, err
	}
	chain := []*Version{child}
	cur := child
	seen := map[string]bool{childID: true}
	for cur.InheritsFrom != "" {
		pid := cur.InheritsFrom
		if seen[pid] {
			break
		}
		seen[pid] = true
		parent, err := LoadVersion(gameDir, pid)
		if err != nil {
			return nil, err
		}
		chain = append(chain, parent)
		cur = parent
	}
	m := &Merged{ID: child.ID, MainClass: child.MainClass, Downloads: map[string]json.RawMessage{}}
	// 库：从父到子，同 name 以子为准（保留首次出现的顺序）
	libs := map[string]Library{}
	var order []string
	for i := len(chain) - 1; i >= 0; i-- {
		v := chain[i]
		for _, lib := range v.Libraries {
			if _, ok := libs[lib.Name]; !ok {
				order = append(order, lib.Name)
			}
			libs[lib.Name] = lib
		}
		// 参数：父在前子在后
		m.GameArgs = append(m.GameArgs, v.Arguments.Game...)
		m.JVMArgs = append(m.JVMArgs, v.Arguments.JVM...)
		if v.Assets != "" {
			m.Assets = v.Assets
		}
		if v.AssetIndex != nil {
			m.AssetIndex = v.AssetIndex
		}
	}
	for _, k := range order {
		m.Libraries = append(m.Libraries, libs[k])
	}
	// mainClass 子覆盖父
	for _, v := range chain {
		if v.MainClass != "" {
			m.MainClass = v.MainClass
			break
		}
	}
	return m, nil
}

// Flatten 把带 rules 的参数列表展开成纯字符串列表。
// 关键点：「选项 + 值」成组的参数里值替换成空串时整组丢掉，否则会留下孤立选项。
func Flatten(args []Arg, osn string, features map[string]bool, sub func(string) string) []string {
	var out []string
	for i := range args {
		a := &args[i]
		if a.IsPlain {
			s := ""
			if len(a.Values) > 0 {
				s = sub(a.Values[0])
			}
			if s != "" {
				out = append(out, s)
			}
			continue
		}
		if !RuleAllows(a.Rules, osn, features) {
			continue
		}
		subs := make([]string, 0, len(a.Values))
		drop := false
		for _, v := range a.Values {
			s := sub(v)
			if s == "" {
				drop = true
				break
			}
			subs = append(subs, s)
		}
		if drop {
			continue
		}
		out = append(out, subs...)
	}
	return out
}

// Options 是拼命令用的玩家相关变量。
type Options struct {
	OSName          string
	PlayerName      string
	UUID            string
	AccessToken     string
	ClientID        string
	XUID            string
	UserType        string
	Width           int
	Height          int
	ServerAddress   string
	MaxMemoryMB     int
	ExtraJVM        []string
	LauncherVersion string
	Features        map[string]bool // 可空：默认按下面自动算
}

// BuildCommand 生成 java 启动命令（cmd[0] 是 java 可执行文件）。
func BuildCommand(gameDir, neoforgeID, javaExe string, o Options) ([]string, *Merged, error) {
	osn := o.OSName
	if osn == "" {
		osn = OSName()
	}
	sep := ":"
	if osn == "windows" {
		sep = ";"
	}
	merged, err := MergeVersions(gameDir, neoforgeID)
	if err != nil {
		return nil, nil, err
	}
	features := map[string]bool{
		"is_demo_user":                  false,
		"has_custom_resolution":         o.Width > 0,
		"has_quick_plays_support":       true,
		"is_quick_play_singleplayer":    false,
		"is_quick_play_multiplayer":     o.ServerAddress != "",
		"is_quick_play_realms":          false,
	}
	for k, v := range o.Features {
		features[k] = v
	}
	libRoot := filepath.Join(gameDir, "libraries")
	var cp []string
	for i := range merged.Libraries {
		lib := &merged.Libraries[i]
		if !RuleAllows(lib.Rules, osn, features) {
			continue
		}
		rel := LibraryPath(lib)
		cp = append(cp, filepath.Join(libRoot, filepath.FromSlash(rel)))
	}
	natives := filepath.Join(gameDir, "versions", neoforgeID, "natives")
	_ = os.MkdirAll(natives, 0o755)
	assetsRoot := filepath.Join(gameDir, "assets")
	assetIndex := ""
	if merged.AssetIndex != nil {
		assetIndex = merged.AssetIndex.ID
	}
	if assetIndex == "" {
		assetIndex = merged.Assets
	}
	var maxMem int
	if o.MaxMemoryMB > 0 {
		maxMem = o.MaxMemoryMB
	} else {
		maxMem = 6144
	}
	player := o.PlayerName
	if player == "" {
		player = "Player"
	}
	uuid := o.UUID
	if uuid == "" {
		uuid = strings.Repeat("0", 32)
	}
	tok := o.AccessToken
	if tok == "" {
		tok = "0"
	}
	userType := o.UserType
	if userType == "" {
		userType = "legacy"
	}
	ver := o.LauncherVersion
	if ver == "" {
		ver = "2.0.0"
	}
	vars := map[string]string{
		"library_directory":    libRoot,
		"classpath_separator":  sep,
		"classpath":            strings.Join(cp, sep),
		"version_name":         neoforgeID,
		"version_type":         "cogcraft",
		"natives_directory":    natives,
		"launcher_name":        "cogcraft",
		"launcher_version":     ver,
		"game_directory":       gameDir,
		"assets_root":          assetsRoot,
		"assets_index_name":    assetIndex,
		"auth_player_name":     player,
		"auth_uuid":            uuid,
		"auth_access_token":    tok,
		"clientid":             o.ClientID,
		"auth_xuid":            o.XUID,
		"user_type":            userType,
		"resolution_width":     itoa(o.Width),
		"resolution_height":    itoa(o.Height),
		"quickPlayPath":        "",
		"quickPlaySingleplayer": "",
		"quickPlayMultiplayer": o.ServerAddress,
		"quickPlayRealms":      "",
	}
	sub := func(s string) string {
		for k, v := range vars {
			s = strings.ReplaceAll(s, "${"+k+"}", v)
		}
		return s
	}
	jvmArgs := Flatten(merged.JVMArgs, osn, features, sub)
	gameArgs := Flatten(merged.GameArgs, osn, features, sub)
	cmd := []string{javaExe}
	cmd = append(cmd, fmt.Sprintf("-Xmx%dM", maxMem))
	cmd = append(cmd, o.ExtraJVM...)
	cmd = append(cmd, jvmArgs...)
	cmd = append(cmd, merged.MainClass)
	cmd = append(cmd, gameArgs...)
	out := cmd[:0]
	for _, c := range cmd {
		if c != "" {
			out = append(out, c)
		}
	}
	if merged.MainClass == "" {
		return nil, nil, errors.New("合并后的版本没有 mainClass")
	}
	return out, merged, nil
}

func itoa(n int) string {
	if n == 0 {
		return ""
	}
	neg := n < 0
	if neg {
		n = -n
	}
	var b [20]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	if neg {
		i--
		b[i] = '-'
	}
	return string(b[i:])
}
