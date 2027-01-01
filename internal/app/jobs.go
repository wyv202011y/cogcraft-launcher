package app

import (
	"fmt"
	"sync"
	"time"

	"cogcraft.top/launcher/internal/logging"
)

// Jobs 是后台任务表（对应 1.x _start_job / job_status / waitJob 轮询）。
// RPC handler 把重活丢进来立刻返回 {job: id}，前端用 job_status 轮询到 done。
type Jobs struct {
	mu   sync.Mutex
	seq  int
	tbl  map[string]*job
}

type job struct {
	id     string
	key    string
	done   bool
	start  time.Time
	result any
	err    error
}

// NewJobs 建空表。
func NewJobs() *Jobs {
	return &Jobs{tbl: map[string]*job{}}
}

// Start 起一个后台任务并立刻返回 {job: id, pending: true}。
// fn 里 panic 会被兜住并变成任务失败结果 —— 绝不能让一个任务带走整个进程。
func (j *Jobs) Start(key string, fn func() (any, error)) map[string]any {
	j.mu.Lock()
	j.seq++
	id := fmt.Sprintf("%s-%d", key, j.seq)
	jb := &job{id: id, key: key, start: time.Now()}
	j.tbl[id] = jb
	j.mu.Unlock()

	go func() {
		defer func() {
			if rec := recover(); rec != nil {
				j.finish(jb, nil, fmt.Errorf("内部错误: %v", rec))
			}
		}()
		res, err := fn()
		j.finish(jb, res, err)
	}()
	return map[string]any{"job": id, "pending": true}
}

func (j *Jobs) finish(jb *job, res any, err error) {
	j.mu.Lock()
	jb.done = true
	jb.result = res
	jb.err = err
	j.mu.Unlock()
	if err != nil {
		logging.Warnf("job", "任务 %s 失败: %v", jb.key, err)
	}
}

// Status 查任务状态：{done: bool, result: 任意, error?: string}。
func (j *Jobs) Status(id string) map[string]any {
	j.mu.Lock()
	jb := j.tbl[id]
	var done bool
	var res any
	var err error
	if jb != nil {
		done, res, err = jb.done, jb.result, jb.err
	}
	j.mu.Unlock()
	if jb == nil {
		return map[string]any{"done": true, "result": map[string]any{"error": "任务不存在: " + id}}
	}
	if !done {
		return map[string]any{"done": false}
	}
	if err != nil {
		return map[string]any{"done": true, "result": map[string]any{"error": err.Error()}}
	}
	return map[string]any{"done": true, "result": res}
}
