// Package timex 只放「可取消的等待」。
//
// 架构铁律（docs/plans/2027-01-01-go-rewrite-plan.md §九）：除本包外，全仓库禁止
// time.Sleep —— 所有等待都必须能被 context 打断，否则退出/取消时会被一个睡眠拖死。
package timex

import (
	"context"
	"time"
)

// Sleep 阻塞至多 d；ctx 取消/到 deadline 时提前返回 ctx.Err()。
func Sleep(ctx context.Context, d time.Duration) error {
	if d <= 0 {
		return ctx.Err()
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}
