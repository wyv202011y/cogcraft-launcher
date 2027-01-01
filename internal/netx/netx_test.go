package netx

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestSiteMirrorsAndOrders(t *testing.T) {
	m := SiteMirrors("https://www.cogcraft.top/client/manifest.json")
	if len(m) == 0 || !strings.HasSuffix(m[0], "/client/manifest.json") ||
		!strings.HasPrefix(m[0], "http://123.172.175.222:25585/") {
		t.Fatalf("mirrors=%v", m)
	}
	order := SiteTryOrder("https://www.cogcraft.top/client/manifest.json")
	if len(order) != 2 || order[1] != "https://www.cogcraft.top/client/manifest.json" {
		t.Fatalf("order=%v", order)
	}
	if got := SiteTryOrder("https://example.com/a.json"); len(got) != 1 || got[0] != "https://example.com/a.json" {
		t.Fatalf("non-site order=%v", got)
	}
	if u, ok := LanSiteURL("https://www.cogcraft.top/x/y?a=1"); !ok || u != "http://192.168.3.40:25585/x/y?a=1" {
		t.Fatalf("lan=%v %v", u, ok)
	}
	if _, ok := LanSiteURL("https://example.com/x"); ok {
		t.Fatal("foreign host should not map to lan")
	}
}

func TestLanAuthURL(t *testing.T) {
	u, ok := LanAuthURL("https://cogcraft.top/auth/authenticate")
	if !ok || u != "http://192.168.3.40:8899/auth/authenticate" {
		t.Fatalf("auth url=%v %v", u, ok)
	}
	if _, ok := LanAuthURL("https://cogcraft.top/client/manifest.json"); ok {
		t.Fatal("non-auth path should not map")
	}
	u2, ok := LanAuthURL("http://127.0.0.1:8081/authenticate")
	if !ok || u2 != "http://192.168.3.40:8899/auth/authenticate" {
		t.Fatalf("loopback auth=%v %v", u2, ok)
	}
}

func TestConditionalAndRanges(t *testing.T) {
	body := []byte(`{"ok":true}`)
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/nope" {
			http.NotFound(w, r)
			return
		}
		if r.Header.Get("If-None-Match") == `"v1"` {
			w.Header().Set("ETag", `"v1"`)
			w.WriteHeader(http.StatusNotModified)
			return
		}
		if r.Header.Get("Range") == "bytes=0-0" {
			w.Header().Set("Content-Range", "bytes 0-0/11")
			w.Header().Set("Content-Length", "1")
			w.WriteHeader(http.StatusPartialContent)
			_, _ = w.Write(body[:1])
			return
		}
		w.Header().Set("ETag", `"v1"`)
		w.Header().Set("Last-Modified", "Thu, 01 Jan 2026 00:00:00 GMT")
		_, _ = w.Write(body)
	}))
	defer ts.Close()
	ctx := context.Background()
	c1, err := GetConditional(ctx, ts.URL+"/m.json", "", "", 5*time.Second, 1)
	if err != nil || c1.Status != 200 || string(c1.Body) != string(body) || c1.ETag != `"v1"` {
		t.Fatalf("c1=%+v err=%v", c1, err)
	}
	c2, err := GetConditional(ctx, ts.URL+"/m.json", `"v1"`, "", 5*time.Second, 1)
	if err != nil || c2.Status != 304 {
		t.Fatalf("c2=%+v err=%v", c2, err)
	}
	if !SupportsRanges(ctx, ts.URL+"/m.json") {
		t.Fatal("server supports ranges")
	}
	// 404 是永久错误：不会重试也不会因 Retry-After 长睡
	start := time.Now()
	_, err = GetBytes(ctx, ts.URL+"/nope", 5*time.Second, 3)
	if err == nil || time.Since(start) > 2*time.Second {
		t.Fatalf("404 should fail fast: err=%v took=%v", err, time.Since(start))
	}
	if !Permanent(err) {
		t.Fatalf("404 should be permanent")
	}
}
