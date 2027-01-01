package app

import "sync"

// Events 保存「最后一次事件」，供前端 300ms 轮询 poll() 拿（对应 1.x self.progress）。
// 即时推送是锦上添花，轮询是保底：推失败/界面没响应都不影响功能。
type Events struct {
	mu   sync.Mutex
	seq  int
	kind string
	data map[string]any
}

// Emit 记一条事件，seq 单调递增（前端据此判断是否新事件）。
func (e *Events) Emit(kind string, payload map[string]any) {
	e.mu.Lock()
	e.seq++
	e.kind = kind
	if payload == nil {
		payload = map[string]any{}
	}
	e.data = payload
	e.mu.Unlock()
}

// Snapshot 返回 {seq, kind, data}。
func (e *Events) Snapshot() map[string]any {
	e.mu.Lock()
	defer e.mu.Unlock()
	out := map[string]any{"seq": e.seq, "kind": nil, "data": map[string]any{}}
	if e.kind != "" {
		out["kind"] = e.kind
		out["data"] = e.data
	}
	return out
}
