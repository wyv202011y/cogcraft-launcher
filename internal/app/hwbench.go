package app

import (
	"context"
	"encoding/json"
	"fmt"
	"runtime"
	"time"

	"cogcraft.top/launcher/internal/bench"
	"cogcraft.top/launcher/internal/hardware"
	"cogcraft.top/launcher/internal/logging"
	"cogcraft.top/launcher/internal/store"
)

type hwCacheFile struct {
	FP   string          `json:"fp"`
	At   int64           `json:"at"`
	Data json.RawMessage `json:"data"`
}

// detectHardware 硬件探测（对应 1.x _detect_hardware_cached）：
// Windows 上要起 PowerShell 查 WMI，冷机几秒到十几秒 → 结果缓存 12 小时，换配件（粗指纹变了）自动失效；
// 剩余空间这种会变的值每次现算，不跟缓存走。
func (a *App) detectHardware() {
	fp := hardware.QuickFingerprint()
	a.mu.RLock()
	rawCache := a.settings.HwCache
	javaCfg := ptrStr(a.settings.JavaPath)
	a.mu.RUnlock()

	var c hwCacheFile
	if len(rawCache) > 0 && json.Unmarshal(rawCache, &c) == nil && c.FP == fp && len(c.Data) > 0 &&
		time.Now().Unix()-c.At < 12*3600 {
		var rep hardware.Report
		if json.Unmarshal(c.Data, &rep) == nil {
			rep.Disk.FreeMB = hardware.FreeMB(a.GameDir())
			a.mu.Lock()
			a.hw = rep
			a.hwReady = true
			a.mu.Unlock()
			return
		}
	}

	javaExe := ""
	if p, err := store.FindJava(javaCfg); err == nil {
		javaExe = p
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	rep := hardware.Detect(ctx, javaExe, a.GameDir())
	a.mu.Lock()
	a.hw = rep
	a.hwReady = true
	if b, err := json.Marshal(rep); err == nil {
		if hc, err := json.Marshal(hwCacheFile{FP: fp, At: time.Now().Unix(), Data: b}); err == nil {
			a.settings.HwCache = hc
			a.saveSettingsLocked()
		}
	}
	a.mu.Unlock()
	logging.Infof("hw", "硬件探测完成: cpu=%s threads=%d gpu=%d disk=%s", rep.CPU.Name, rep.CPU.Threads, len(rep.GPU), rep.Disk.Type)
}

// loadBench 把 settings.bench 读进内存；硬件指纹对不上（换配件）就当没有。
func (a *App) loadBench() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.benchRes = nil
	if len(a.settings.Bench) == 0 {
		return
	}
	var r bench.Result
	if json.Unmarshal(a.settings.Bench, &r) != nil || !r.OK {
		return
	}
	if r.HwFP == "" || r.HwFP != bench.HwFingerprint(a.hw) {
		return
	}
	a.benchRes = &r
}

func benchResultMap(r bench.Result) map[string]any {
	b, err := json.Marshal(r)
	if err != nil {
		return map[string]any{"ok": false, "error": "结果序列化失败"}
	}
	out := map[string]any{}
	_ = json.Unmarshal(b, &out)
	return out
}

// Benchmark 跑性能微基准（RPC "benchmark"）。
// 已测过直接返回缓存；没测过丢后台，返回 {ok:false, pending:true}，测完 emit("bench") 推回界面。
// 为什么不在调用里直接跑：JS→Go 的 RPC 要走桥，在前台跑 3.4 秒界面就没反应了。
func (a *App) Benchmark(force bool) any {
	a.mu.Lock()
	if a.benchRes != nil && a.benchRes.OK && !force {
		r := *a.benchRes
		a.mu.Unlock()
		return r
	}
	if a.benchRunning {
		a.mu.Unlock()
		return map[string]any{"ok": false, "pending": true}
	}
	a.benchRunning = true
	hw := a.hw
	javaCfg := ptrStr(a.settings.JavaPath)
	a.mu.Unlock()

	go func() {
		defer func() {
			a.mu.Lock()
			a.benchRunning = false
			a.mu.Unlock()
			if rec := recover(); rec != nil {
				logging.Errorf("bench", "性能测试 panic: %v", rec)
				a.Emit("bench", map[string]any{"ok": false, "error": fmt.Sprint("内部错误: ", rec)})
			}
		}()

		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
		defer cancel()
		res := bench.Measure(ctx, javaCfg, hw, a.dataDir)
		if res.OK {
			a.mu.Lock()
			a.benchRes = &res
			if b, err := json.Marshal(res); err == nil {
				a.settings.Bench = b
			}
			if res.Low1Low && runtime.GOOS == "windows" {
				a.settings.BoostPriorityNext = true
			}
			a.saveSettingsLocked()
			a.mu.Unlock()
			logging.Infof("bench", "%s", bench.Summary(res))
			if res.Low1Low {
				msg := fmt.Sprintf("1%% low 偏低（最慢 1%% 帧 %.3fms）", benchNum(res.Raw, "low1_ms"))
				if runtime.GOOS == "windows" {
					msg += "，下次启动会尝试提高游戏进程优先级"
				}
				a.Emit("notice", map[string]any{"text": msg})
			}
		} else {
			logging.Warnf("bench", "性能测试失败: %s", res.Error)
		}
		a.Emit("bench", benchResultMap(res))
	}()
	return map[string]any{"ok": false, "pending": true}
}

func benchNum(raw map[string]any, key string) float64 {
	if raw == nil {
		return 0
	}
	if f, ok := raw[key].(float64); ok {
		return f
	}
	return 0
}
