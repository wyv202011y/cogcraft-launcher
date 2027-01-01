package store

import (
	"encoding/json"
	"os"
	"strings"
	"testing"
)

func TestTargetGameDirWindowsPaths(t *testing.T) {
	sep := "\\"
	cases := map[string]string{
		`D:`:                    `D:\cogcraft-client`,
		`D:\`:                  `D:\cogcraft-client`,
		`D:Games`:               `D:\Games\cogcraft-client`,
		`D:\Games`:             `D:\Games\cogcraft-client`,
		`D:\Minecraft\client`: `D:\Minecraft\client`,
		`F:\cogcraft-client`:   `F:\cogcraft-client`,
		`  "D:\Games"  `:       `D:\Games\cogcraft-client`,
	}
	for in, want := range cases {
		if got := TargetGameDirWith(in, sep); got != want {
			t.Errorf("TargetGameDirWith(%q)=%q want %q", in, got, want)
		}
	}
	if got := TargetGameDirWith(`F:\cogcraft-client`, sep); strings.Count(got, "cogcraft-client") != 1 {
		t.Errorf("套娃了：%s", got)
	}
	if got := FixDriveRelativeWith(`D:cogcraft-client`, sep); got != `D:\cogcraft-client` {
		t.Errorf("fix drive relative: %s", got)
	}
	if got := FixDriveRelativeWith(`D:\Games`, sep); got != `D:\Games` {
		t.Errorf("must not touch normal path: %s", got)
	}
}

func TestSettingsRoundTripKeepsUnknown(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("COGCRAFT_DATA_DIR", dir)
	// 预置一份含未知字段的 settings
	raw := `{"player_name":"阿王","mode":"test","variant":"test-simple","memory_mb":4096,"future_key":{"a":1}}`
	if err := os.WriteFile(SettingsPath(dir), []byte(raw), 0o644); err != nil {
		t.Fatal(err)
	}
	st := LoadSettings(dir)
	if st.PlayerName != "阿王" || st.Mode != "test" || st.Variant == nil || *st.Variant != "test-simple" ||
		st.MemoryMB == nil || *st.MemoryMB != 4096 {
		t.Fatalf("load wrong: %+v", st)
	}
	if !st.AutoJoin || !st.Windowed || st.Tier != "normal" {
		t.Fatalf("defaults wrong: %+v", st)
	}
	if st.GameDir == nil || !strings.HasSuffix(*st.GameDir, "client") {
		t.Fatalf("game_dir default wrong: %v", st.GameDir)
	}
	if err := SaveSettings(dir, st); err != nil {
		t.Fatal(err)
	}
	b, _ := os.ReadFile(SettingsPath(dir))
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		t.Fatal(err)
	}
	if _, ok := m["future_key"]; !ok {
		t.Fatalf("unknown key lost: %s", b)
	}
	if m["player_name"] != "阿王" {
		t.Fatalf("player_name broken: %s", b)
	}
}
