// genwinres 生成 Windows 资源对象（.syso）：应用图标、版本信息、manifest。
// 由 ci/build_go.py 在 Windows 构建前调用；产物 rsrc_windows_<arch>.syso 放仓库根，
// go build 会按文件名里的 GOOS/GOARCH 自动链接进 exe。
package main

import (
	"flag"
	"fmt"
	"os"

	"github.com/tc-hib/winres"
	"github.com/tc-hib/winres/version"
)

func main() {
	arch := flag.String("arch", "amd64", "目标架构：amd64|arm64")
	out := flag.String("out", "", "输出 .syso 路径（默认 rsrc_windows_<arch>.syso）")
	ver := flag.String("ver", "2.0.0", "版本号（写进文件属性；非数字后缀会被忽略）")
	ico := flag.String("ico", "assets/icon.ico", "图标文件")
	flag.Parse()

	var wa winres.Arch
	switch *arch {
	case "amd64":
		wa = winres.ArchAMD64
	case "arm64":
		wa = winres.ArchARM64
	default:
		fmt.Fprintf(os.Stderr, "不支持的架构: %s\n", *arch)
		os.Exit(2)
	}

	rs := winres.ResourceSet{}

	f, err := os.Open(*ico)
	if err != nil {
		fmt.Fprintln(os.Stderr, "读图标失败:", err)
		os.Exit(1)
	}
	icon, err := winres.LoadICO(f)
	f.Close()
	if err != nil {
		fmt.Fprintln(os.Stderr, "解析 ico 失败:", err)
		os.Exit(1)
	}
	// 资源 ID 1：Explorer 取图标组里 ID 最小的那个当 exe 文件图标
	if err := rs.SetIcon(winres.ID(1), icon); err != nil {
		fmt.Fprintln(os.Stderr, "写入图标资源失败:", err)
		os.Exit(1)
	}

	vi := version.Info{}
	vi.SetFileVersion(*ver)
	vi.SetProductVersion(*ver)
	for k, v := range map[string]string{
		version.ProductName:      "像素工坊",
		version.FileDescription:  "像素工坊启动器",
		version.CompanyName:      "CogCraft",
		version.InternalName:     "cogcraft",
		version.OriginalFilename: "cogcraft.exe",
		version.LegalCopyright:   "© CogCraft",
	} {
		_ = vi.Set(version.LangNeutral, k, v)
	}
	rs.SetVersionInfo(vi)

	rs.SetManifest(winres.AppManifest{
		Description:         "像素工坊启动器",
		Compatibility:       winres.Win10AndAbove,
		ExecutionLevel:      winres.AsInvoker,
		DPIAwareness:        winres.DPIPerMonitorV2,
		UseCommonControlsV6: true,
	})

	outPath := *out
	if outPath == "" {
		outPath = "rsrc_windows_" + *arch + ".syso"
	}
	of, err := os.Create(outPath)
	if err != nil {
		fmt.Fprintln(os.Stderr, "创建输出失败:", err)
		os.Exit(1)
	}
	if err := rs.WriteObject(of, wa); err != nil {
		of.Close()
		fmt.Fprintln(os.Stderr, "写入资源对象失败:", err)
		os.Exit(1)
	}
	if err := of.Close(); err != nil {
		fmt.Fprintln(os.Stderr, "关闭输出失败:", err)
		os.Exit(1)
	}
	st, _ := os.Stat(outPath)
	var size int64
	if st != nil {
		size = st.Size()
	}
	fmt.Printf("+ %s (%d bytes)\n", outPath, size)
}
