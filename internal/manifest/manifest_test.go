package manifest

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestValidateAndTier(t *testing.T) {
	raw := `{
	  "schema": 1, "client_id": "cogcraft",
	  "minecraft": {"version": "1.21.1", "type": "release"},
	  "modloader": {"version": "21.1.268"},
	  "variants": [
	    {"id": "full", "name": "高配版", "access": "public", "files": [{"path": "mods/a.jar", "url": "http://x/a"}]},
	    {"id": "test-full", "name": "测试版", "access": "beta", "files": []}
	  ]
	}`
	var m Manifest
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatal(err)
	}
	if err := Validate(&m); err != nil {
		t.Fatal(err)
	}
	if m.Modloader.Type != "neoforge" || m.Variants[0].MinRAMMB != 3072 {
		t.Fatalf("defaults not applied: %+v", m)
	}
	if len(VisibleVariants(&m, "normal")) != 1 || len(VisibleVariants(&m, "beta")) != 2 {
		t.Fatalf("tier filter wrong")
	}
	if v := PickVariant(&m, "test-full", "normal"); v.ID != "full" {
		t.Fatalf("test-full should be hidden for normal, got %s", v.ID)
	}
	if v := PickVariant(&m, "test-full", "admin"); v.ID != "test-full" {
		t.Fatalf("admin should see test-full, got %s", v.ID)
	}
	if err := Validate(&Manifest{Schema: 99}); err == nil {
		t.Fatal("schema too new should fail")
	}
}

func TestPlanSyncFirstOnlyAndStale(t *testing.T) {
	gd := t.TempDir()
	write := func(rel, content string) {
		p := filepath.Join(gd, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("mods/tacz-neoforge-1.21.1-1.2.0.jar", "new")
	write("mods/tacz-neoforge-1.21.1-1.0.5.jar", "old")
	write("mods/player-extra.jar", "extra")
	write("options.txt", "player-modified")
	v := &Variant{
		ID: "full",
		Files: []File{
			{Path: "mods/tacz-neoforge-1.21.1-1.2.0.jar", URL: "u", Size: 3, SHA1: "xxx"},
			{Path: "options.txt", URL: "u", Size: 999, FirstOnly: true},
			{Path: "mods/missing.jar", URL: "u", Size: 10, SHA1: "yyy"},
		},
	}
	plan := PlanSync(v, gd, false, nil)
	if len(plan.Stale) != 1 || plan.Stale[0] != "mods/tacz-neoforge-1.21.1-1.0.5.jar" {
		t.Fatalf("stale=%v", plan.Stale)
	}
	// extra 包含所有「清单外」的 jar（旧版本 jar 也算清单外）；stale 只是其中同族的那一个
	if len(plan.Extra) != 2 {
		t.Fatalf("extra=%v", plan.Extra)
	}
	extraJoin := strings.Join(plan.Extra, ",")
	if !strings.Contains(extraJoin, "player-extra.jar") || !strings.Contains(extraJoin, "1.0.5.jar") {
		t.Fatalf("extra=%v", plan.Extra)
	}
	// options.txt 本地已有且 first_only → 就绪不覆盖（即便 size 不符）
	foundReady := false
	for _, f := range plan.Ready {
		if f.Path == "options.txt" {
			foundReady = true
		}
	}
	if !foundReady {
		t.Fatal("first_only existing file should be ready")
	}
	// missing.jar 要下载
	if len(plan.Download) != 1 || plan.Download[0].Path != "mods/missing.jar" {
		t.Fatalf("download=%v", plan.Download)
	}
	if plan.BytesNeeded != 10 {
		t.Fatalf("bytes_needed=%d", plan.BytesNeeded)
	}
	// delete 里包含 stale + extra
	joined := strings.Join(plan.Delete, ",")
	if !strings.Contains(joined, "tacz-neoforge-1.21.1-1.0.5.jar") || !strings.Contains(joined, "player-extra.jar") {
		t.Fatalf("delete=%v", plan.Delete)
	}
}

func TestCacheTrustedAndFetch304(t *testing.T) {
	body := `{"schema":1,"client_id":"cogcraft","minecraft":{"version":"1.21.1"},"modloader":{"version":"21.1.268"},"variants":[{"id":"full","name":"F","files":[]}]}`
	reqCount := 0
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reqCount++
		if r.Header.Get("If-None-Match") == `"e1"` {
			w.WriteHeader(http.StatusNotModified)
			return
		}
		w.Header().Set("ETag", `"e1"`)
		_, _ = w.Write([]byte(body))
	}))
	defer ts.Close()
	dir := t.TempDir()
	m, err := Fetch(context.Background(), ts.URL+"/manifest.json", 3*time.Second, dir, false)
	if err != nil || m.ClientID != "cogcraft" {
		t.Fatalf("fetch err=%v", err)
	}
	m2, err := Fetch(context.Background(), ts.URL+"/manifest.json", 3*time.Second, dir, true)
	if err != nil || !m2.NotModified {
		t.Fatalf("second fetch should be 304: err=%v nm=%v", err, m2 != nil && m2.NotModified)
	}

	// cache 命中时不再算 sha1
	gd := t.TempDir()
	p := filepath.Join(gd, "a.bin")
	if err := os.WriteFile(p, []byte("hello"), 0o644); err != nil {
		t.Fatal(err)
	}
	fi, _ := os.Stat(p)
	cache := map[string]CacheEntry{"a.bin": {Size: fi.Size(), Mtime: fi.ModTime().Unix(), SHA1: "abc"}}
	v := &Variant{Files: []File{{Path: "a.bin", URL: "u", Size: fi.Size(), SHA1: "abc"}}}
	plan := PlanSync(v, gd, true, cache)
	if plan.Hashed != 0 || plan.Trusted != 1 || len(plan.Ready) != 1 {
		t.Fatalf("trusted path wrong: %+v", plan)
	}
	// 不带 cache 就会真算 sha1 → 不匹配 → 要重下
	plan2 := PlanSync(v, gd, true, map[string]CacheEntry{})
	if plan2.Hashed != 1 || len(plan2.Download) != 1 {
		t.Fatalf("hash path wrong: %+v", plan2)
	}
}
