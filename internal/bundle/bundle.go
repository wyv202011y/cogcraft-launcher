// Package bundle 是资源包（bundle）：把客户端变体的文件打成一个 zip，玩家导入后跳过大量下载。
// 对应 1.x engine/bundle.py。
//
// 包格式（普通 zip，全部是相对路径，和清单里的 path 一致）：
//
//	bundle.json   {"schema":1,"variant":...,"title":...,"files":[{"path","size","sha1"},...]}
//	mods/...      清单里该变体的文件，原路径原文件名
//	config/...
//
// 只带清单里该变体列出的文件（不多带玩家的私货），导出前/导入后各校验一次 sha1。
package bundle

import (
	"archive/zip"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"cogcraft.top/launcher/internal/manifest"
	"cogcraft.top/launcher/internal/netx"
	"cogcraft.top/launcher/internal/platform"
)

const (
	Schema   = 1
	MetaName = "bundle.json"
)

type metaFile struct {
	Path string `json:"path"`
	Size int64  `json:"size"`
	SHA1 string `json:"sha1"`
}

type meta struct {
	Schema          int        `json:"schema"`
	Variant         string     `json:"variant"`
	Title           string     `json:"title"`
	ManifestUpdated string     `json:"manifest_updated"`
	Created         string     `json:"created"`
	Files           []metaFile `json:"files"`
}

// NormRel 清单里的 path → zip 内用的相对路径；不安全的（..、绝对路径、盘符）返回 ""。
func NormRel(rel string) string {
	s := strings.TrimSpace(rel)
	s = strings.ReplaceAll(s, "\\", "/")
	s = strings.TrimLeft(s, "/")
	if s == "" || s == "." || s == ".." {
		return ""
	}
	parts := strings.Split(s, "/")
	for _, p := range parts {
		if p == "" || p == "." || p == ".." {
			return ""
		}
	}
	if strings.Contains(parts[0], ":") {
		return ""
	}
	return s
}

// FindVariant 在清单里找指定变体。
func FindVariant(mf *manifest.Manifest, variantID string) *manifest.Variant {
	if mf == nil {
		return nil
	}
	for i := range mf.Variants {
		if mf.Variants[i].ID == variantID {
			return &mf.Variants[i]
		}
	}
	return nil
}

// Export 把 gameDir 里属于 variantID 的文件打成 destZip。
//
// strict=true 时：文件缺失或 sha1 不符就不打（管理员导出的一定是完整且正确的一份）。
// progress(当前序号, 总数) 可为 nil。
func Export(gameDir string, mf *manifest.Manifest, variantID, destZip string, progress func(int, int)) map[string]any {
	v := FindVariant(mf, variantID)
	if v == nil {
		return map[string]any{"ok": false, "error": fmt.Sprintf("清单里没有变体 %s", variantID)}
	}
	type item struct {
		rel  string
		src  string
		size int64
		sha  string
	}
	var todo []item
	var missing, mismatch []string
	for _, f := range v.Files {
		rel := NormRel(f.Path)
		if rel == "" {
			continue
		}
		src := filepath.Join(gameDir, filepath.FromSlash(rel))
		fi, err := os.Stat(src)
		if err != nil || fi.IsDir() {
			missing = append(missing, rel)
			continue
		}
		want := strings.ToLower(f.SHA1)
		if want != "" {
			got, herr := netx.Sha1File(src)
			if herr != nil || got != want {
				mismatch = append(mismatch, rel)
				continue
			}
		} else {
			got, herr := netx.Sha1File(src)
			if herr != nil {
				mismatch = append(mismatch, rel)
				continue
			}
			want = got
		}
		size := f.Size
		if size <= 0 {
			size = fi.Size()
		}
		todo = append(todo, item{rel: rel, src: src, size: size, sha: want})
	}
	if len(missing) > 0 || len(mismatch) > 0 {
		return map[string]any{
			"ok": false,
			"error": fmt.Sprintf("导出失败：客户端里这份文件不全/不对（先让启动器同步完再导出）缺 %d 个，内容不符 %d 个",
				len(missing), len(mismatch)),
			"missing":  capStrings(missing, 20),
			"mismatch": capStrings(mismatch, 20),
		}
	}

	tmp := destZip + ".part"
	total := len(todo)
	var nbytes int64
	fail := func(err error) map[string]any {
		_ = os.Remove(tmp)
		return map[string]any{"ok": false, "error": fmt.Sprintf("写资源包失败：%v", err)}
	}

	zf, err := os.Create(tmp)
	if err != nil {
		return fail(err)
	}
	zw := zip.NewWriter(zf)
	m := meta{
		Schema:          Schema,
		Variant:         variantID,
		Title:           firstNonEmpty(v.Name, variantID),
		ManifestUpdated: mf.Updated,
		Created:         time.Now().Format("2006-01-02 15:04:05"),
		Files:           make([]metaFile, 0, total),
	}
	for _, it := range todo {
		m.Files = append(m.Files, metaFile{Path: it.rel, Size: it.size, SHA1: it.sha})
	}
	mb, err := json.MarshalIndent(m, "", " ")
	if err != nil {
		zw.Close()
		zf.Close()
		return fail(err)
	}
	mw, err := zw.CreateHeader(&zip.FileHeader{Name: MetaName, Method: zip.Store, Modified: time.Now()})
	if err != nil {
		zw.Close()
		zf.Close()
		return fail(err)
	}
	if _, err := mw.Write(mb); err != nil {
		zw.Close()
		zf.Close()
		return fail(err)
	}
	for i, it := range todo {
		w, err := zw.CreateHeader(&zip.FileHeader{Name: it.rel, Method: zip.Store, Modified: time.Now()})
		if err != nil {
			zw.Close()
			zf.Close()
			return fail(err)
		}
		src, err := os.Open(it.src)
		if err != nil {
			zw.Close()
			zf.Close()
			return fail(err)
		}
		n, cerr := io.Copy(w, src)
		src.Close()
		if cerr != nil {
			zw.Close()
			zf.Close()
			return fail(cerr)
		}
		nbytes += n
		if progress != nil {
			progress(i+1, total)
		}
	}
	if err := zw.Close(); err != nil {
		zf.Close()
		return fail(err)
	}
	if err := zf.Close(); err != nil {
		return fail(err)
	}
	if err := platform.ReplaceRetry(tmp, destZip); err != nil {
		return fail(err)
	}
	fi, _ := os.Stat(destZip)
	var size int64
	if fi != nil {
		size = fi.Size()
	}
	return map[string]any{
		"ok": true, "variant": variantID, "title": m.Title,
		"files": total, "bytes": nbytes, "missing": []string{}, "mismatch": []string{},
		"path": destZip, "size": size, "name": filepath.Base(destZip),
	}
}

// Import 把资源包解到 gameDir。每个文件都校验 sha1，不符的不落盘（记进 failed）。
// 不会删任何东西：包里没提到的文件原样保留。
func Import(zipPath, gameDir string, progress func(int, int)) map[string]any {
	zr, err := zip.OpenReader(zipPath)
	if err != nil {
		return map[string]any{"ok": false, "error": fmt.Sprintf("打不开这个 zip：%v", err)}
	}
	defer zr.Close()

	var metaEntry *zip.File
	for _, f := range zr.File {
		if f.Name == MetaName {
			metaEntry = f
			break
		}
	}
	if metaEntry == nil {
		return map[string]any{"ok": false, "error": "这不是资源包（里面没有 bundle.json）"}
	}
	rc, err := metaEntry.Open()
	if err != nil {
		return map[string]any{"ok": false, "error": fmt.Sprintf("bundle.json 坏了：%v", err)}
	}
	var raw bytes.Buffer
	_, cerr := io.Copy(&raw, io.LimitReader(rc, 8<<20))
	rc.Close()
	if cerr != nil {
		return map[string]any{"ok": false, "error": fmt.Sprintf("bundle.json 坏了：%v", cerr)}
	}
	var m meta
	if err := json.Unmarshal(raw.Bytes(), &m); err != nil {
		return map[string]any{"ok": false, "error": fmt.Sprintf("bundle.json 坏了：%v", err)}
	}
	if m.Schema != Schema {
		return map[string]any{"ok": false, "error": "资源包格式不认识（可能太新或太旧）"}
	}
	if len(m.Files) == 0 {
		return map[string]any{"ok": false, "error": "资源包里没有文件清单"}
	}

	names := map[string]bool{}
	for _, f := range zr.File {
		names[f.Name] = true
	}
	var applied, skipped int
	var failed []string
	total := len(m.Files)
	for i, f := range m.Files {
		rel := NormRel(f.Path)
		want := strings.ToLower(f.SHA1)
		if rel == "" || !names[rel] {
			failed = append(failed, f.Path)
			continue
		}
		dest := filepath.Join(gameDir, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
			failed = append(failed, rel)
			continue
		}
		tmp := dest + ".bundlepart"
		if err := extractEntry(zr, rel, tmp); err != nil {
			_ = os.Remove(tmp)
			failed = append(failed, rel)
			continue
		}
		if want != "" {
			got, herr := netx.Sha1File(tmp)
			if herr != nil || got != want {
				_ = os.Remove(tmp)
				failed = append(failed, rel)
				continue
			}
		}
		if fi, serr := os.Stat(tmp); serr == nil {
			if di, derr := os.Stat(dest); derr == nil && di.Size() == fi.Size() {
				if want == "" {
					if got, herr := netx.Sha1File(dest); herr == nil && got == want {
						_ = os.Remove(tmp)
						skipped++
						if progress != nil {
							progress(i+1, total)
						}
						continue
					}
				} else if got, herr := netx.Sha1File(dest); herr == nil && got == want {
					_ = os.Remove(tmp)
					skipped++
					if progress != nil {
						progress(i+1, total)
					}
					continue
				}
			}
		}
		if err := platform.ReplaceRetry(tmp, dest); err != nil {
			_ = os.Remove(tmp)
			failed = append(failed, rel)
		} else {
			applied++
		}
		if progress != nil {
			progress(i+1, total)
		}
	}
	return map[string]any{
		"ok": true, "variant": m.Variant, "title": m.Title,
		"applied": applied, "skipped": skipped,
		"failed": capStrings(failed, 20), "failed_count": len(failed), "total": total,
	}
}

func extractEntry(zr *zip.ReadCloser, name, tmp string) error {
	var entry *zip.File
	for _, f := range zr.File {
		if f.Name == name {
			entry = f
			break
		}
	}
	if entry == nil {
		return fmt.Errorf("资源包里没有 %s", name)
	}
	rc, err := entry.Open()
	if err != nil {
		return err
	}
	defer rc.Close()
	out, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, io.LimitReader(rc, 8<<30)); err != nil {
		out.Close()
		return err
	}
	return out.Close()
}

func capStrings(in []string, n int) []string {
	if len(in) > n {
		return in[:n]
	}
	return in
}

func firstNonEmpty(a, b string) string {
	if strings.TrimSpace(a) != "" {
		return a
	}
	return b
}
