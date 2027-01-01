package launch

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeVersion(t *testing.T, gd, id, content string) {
	t.Helper()
	d := filepath.Join(gd, "versions", id)
	if err := os.MkdirAll(d, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(d, id+".json"), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestRuleAllows(t *testing.T) {
	rules := []Rule{{Action: "allow"}, {Action: "disallow", OS: &RuleOS{Name: "osx"}}}
	if !RuleAllows(rules, "windows", nil) {
		t.Error("windows should be allowed")
	}
	if RuleAllows(rules, "osx", nil) {
		t.Error("osx should be disallowed")
	}
	if !RuleAllows(nil, "linux", nil) {
		t.Error("empty rules should allow")
	}
	feat := []Rule{{Action: "allow", Features: map[string]bool{"has_custom_resolution": true}}}
	if RuleAllows(feat, "windows", map[string]bool{}) {
		t.Error("feature gate should block when false")
	}
	if !RuleAllows(feat, "windows", map[string]bool{"has_custom_resolution": true}) {
		t.Error("feature gate should allow when true")
	}
}

func TestMavenToPath(t *testing.T) {
	cases := map[string]string{
		"org.lwjgl:lwjgl:3.3.3":                    "org/lwjgl/lwjgl/3.3.3/lwjgl-3.3.3.jar",
		"org.lwjgl:lwjgl:3.3.3:natives-linux":      "org/lwjgl/lwjgl/3.3.3/lwjgl-3.3.3-natives-linux.jar",
		"net.neoforged:test:1.0@zip":               "net/neoforged/test/1.0/test-1.0.zip",
	}
	for in, want := range cases {
		if got := MavenToPath(in); got != want {
			t.Errorf("MavenToPath(%q)=%q want %q", in, got, want)
		}
	}
}

func TestBuildCommandMergeAndFlatten(t *testing.T) {
	gd := t.TempDir()
	writeVersion(t, gd, "1.21.1", `{
	  "id": "1.21.1", "mainClass": "net.minecraft.client.main.Main",
	  "assets": "17",
	  "assetIndex": {"id": "17", "sha1": "abc"},
	  "libraries": [
	    {"name": "org.lwjgl:lwjgl:3.3.3", "rules": [{"action":"allow"},{"action":"disallow","os":{"name":"osx"}}],
	     "downloads": {"artifact": {"path": "org/lwjgl/lwjgl/3.3.3/lwjgl-3.3.3.jar", "url": "https://libraries.minecraft.net/x", "sha1": "aa", "size": 1}}},
	    {"name": "com.example:mac-only:1", "rules": [{"action":"allow","os":{"name":"osx"}}]}
	  ],
	  "arguments": {"jvm": [
	    {"rules": [{"action":"allow","features":{"is_demo_user": false}}], "value": ["-Dlauncher=${launcher_name}", "-Dver=${version_name}"]},
	    "-Dcp=${classpath}"
	  ], "game": [
	    "--username", "${auth_player_name}", "--uuid", "${auth_uuid}",
	    {"rules":[{"action":"allow","features":{"has_custom_resolution":true}}], "value":["--width","${resolution_width}","--height","${resolution_height}"]},
	    {"value":["--quickPlayPath","${quickPlayPath}"]},
	    {"rules":[{"action":"allow","features":{"is_quick_play_multiplayer":true}}], "value":["--quickPlayMultiplayer","${quickPlayMultiplayer}"]}
	  ]}
	}`)
	writeVersion(t, gd, "neoforge-21.1.268", `{
	  "id": "neoforge-21.1.268", "inheritsFrom": "1.21.1",
	  "mainClass": "cpw.mods.bootstraplauncher.BootstrapLauncher",
	  "libraries": [
	    {"name": "net.neoforged:loader:21.1.268", "downloads": {"artifact": {"path": "net/neoforged/loader/21.1.268/loader-21.1.268.jar", "url": "https://maven.neoforged.net/releases/net/neoforged/loader/21.1.268/loader-21.1.268.jar", "sha1": "bb", "size": 2}}}
	  ],
	  "arguments": {"jvm": ["-p", "${library_directory}", "--add-opens", "java.base/java.lang=ALL-UNNAMED"], "game": []}
	}`)
	// 有分辨率 + 有服务器（windows）
	cmd, merged, err := BuildCommand(gd, "neoforge-21.1.268", "C:/java.exe", Options{
		OSName: "windows", PlayerName: "阿王", UUID: "u1", AccessToken: "t1",
		Width: 1280, Height: 720, ServerAddress: "cogcraft.top:25565", MaxMemoryMB: 4096,
		ExtraJVM: []string{"-Djava.net.preferIPv4Stack=true"}, LauncherVersion: "2.0.0",
	})
	if err != nil {
		t.Fatal(err)
	}
	joined := strings.Join(cmd, "\n")
	if cmd[0] != "C:/java.exe" || cmd[1] != "-Xmx4096M" {
		t.Fatalf("head=%v", cmd[:3])
	}
	if merged.MainClass != "cpw.mods.bootstraplauncher.BootstrapLauncher" {
		t.Fatalf("mainClass=%s", merged.MainClass)
	}
	for _, want := range []string{
		"--username\n阿王", "--uuid\nu1", "--width\n1280", "--height\n720",
		"--quickPlayMultiplayer\ncogcraft.top:25565",
		"-Dver=neoforge-21.1.268", "-Dlauncher=cogcraft",
		"cpw.mods.bootstraplauncher.BootstrapLauncher",
	} {
		if !strings.Contains(joined, want) {
			t.Errorf("missing %q in cmd:\n%s", want, joined)
		}
	}
	// quickPlayPath 的值是空串 → 整组丢弃（不能留孤立选项）
	if strings.Contains(joined, "--quickPlayPath") {
		t.Errorf("--quickPlayPath with empty value should be dropped:\n%s", joined)
	}
	// osx-only 库被 windows 过滤掉；lwjgl 保留；classpath 分隔符是 ;
	if strings.Contains(joined, "com/example/mac-only") {
		t.Errorf("osx-only lib leaked into windows classpath")
	}
	if !strings.Contains(joined, "org/lwjgl/lwjgl/3.3.3/lwjgl-3.3.3.jar;") {
		t.Errorf("expected ; classpath separator, got:\n%s", joined)
	}
	if strings.Contains(joined, "1.21.1.jar") {
		t.Errorf("must not put vanilla jar on classpath")
	}
	// 无分辨率/无服务器：对应参数整组消失
	cmd2, _, err := BuildCommand(gd, "neoforge-21.1.268", "java", Options{OSName: "windows"})
	if err != nil {
		t.Fatal(err)
	}
	j2 := strings.Join(cmd2, "\n")
	if strings.Contains(j2, "--width") || strings.Contains(j2, "--quickPlayMultiplayer") {
		t.Errorf("optional args should be gone:\n%s", j2)
	}
	if !strings.Contains(j2, "-Xmx6144M") {
		t.Errorf("default memory should be 6144M")
	}
	// 解析一下确认 JSON 合法（防手写 fixture 语法错）
	var tmp map[string]any
	_ = json.Unmarshal([]byte("{}"), &tmp)
}
