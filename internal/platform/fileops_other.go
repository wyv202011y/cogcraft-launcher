//go:build !windows

package platform

import "os"

// 类 Unix 是 unlink 语义：替换/改名/删除不会因为「别的进程还开着」而失败，直接做。

func ReplaceRetry(src, dst string) error { return os.Rename(src, dst) }
func RenameRetry(src, dst string) error  { return os.Rename(src, dst) }
func RmtreeRetry(path string) error      { return os.RemoveAll(path) }
