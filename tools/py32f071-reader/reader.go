package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

const flashSize = 128 * 1024

//go:embed read-flash.cfg
var readerConfig []byte

//go:embed swd-common.cfg
var commonConfig []byte

type options struct {
	output, backend string
	khz             int
	hla             bool
}

type report struct {
	path, sha256, log string
	sp, resetVector   uint32
}

type launchBackend func(context.Context, string, string, []string) ([]byte, error)

func backendDir() (string, error) {
	self, err := os.Executable()
	if err != nil {
		return "", err
	}
	return filepath.Join(filepath.Dir(self), "OpenOCD"), nil
}

func runOpenOCD(ctx context.Context, exe, scratch string, args []string) ([]byte, error) {
	cmd := exec.CommandContext(ctx, exe, args...)
	cmd.Dir = scratch
	configureCommand(cmd)
	return cmd.CombinedOutput()
}

func readSave(ctx context.Context, opts options, launch launchBackend) (report, error) {
	var result report
	if opts.khz != 50 && opts.khz != 100 && opts.khz != 400 {
		return result, fmt.Errorf("SWD 时钟可选 50、100 或 400 kHz")
	}
	if strings.TrimSpace(opts.output) == "" || !strings.EqualFold(filepath.Ext(opts.output), ".bin") {
		return result, fmt.Errorf("请选择以 .bin 结尾的备份文件")
	}
	destination, err := filepath.Abs(opts.output)
	if err != nil {
		return result, err
	}
	if _, err := os.Lstat(destination); err == nil {
		return result, fmt.Errorf("备份文件已存在，请换个名称: %w", os.ErrExist)
	} else if !errors.Is(err, os.ErrNotExist) {
		return result, err
	}
	if dir, err := os.Stat(filepath.Dir(destination)); err != nil {
		return result, fmt.Errorf("打开备份目录: %w", err)
	} else if !dir.IsDir() {
		return result, fmt.Errorf("备份路径的上一级不是目录")
	}
	job, err := prepareSWD(opts.backend)
	if err != nil {
		return result, err
	}
	defer os.RemoveAll(job.dir)
	const config = "read-flash.cfg"
	if err := job.put(config, readerConfig); err != nil {
		return result, err
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Minute)
	defer cancel()
	log, err := job.run(ctx, opts, config, nil, launch)
	result.log = string(log)
	if ctx.Err() != nil {
		return result, fmt.Errorf("读取中断或超时: %w", ctx.Err())
	}
	if err != nil {
		return result, fmt.Errorf("OpenOCD 未完成读取，请查看日志: %w", err)
	}
	if !completeLog(result.log) {
		return result, fmt.Errorf("未收到双读完成标记，请查看日志")
	}
	first, err := os.ReadFile(filepath.Join(job.dir, "pass1.bin"))
	if err != nil {
		return result, fmt.Errorf("读取第一份镜像: %w", err)
	}
	second, err := os.ReadFile(filepath.Join(job.dir, "pass2.bin"))
	if err != nil {
		return result, fmt.Errorf("读取第二份镜像: %w", err)
	}
	if len(first) != flashSize || len(second) != flashSize {
		return result, fmt.Errorf("读回长度异常，收到 %d B 和 %d B，预期各 %d B", len(first), len(second), flashSize)
	}
	if !bytes.Equal(first, second) {
		return result, fmt.Errorf("两次读回内容不同，未保存备份")
	}
	if bytes.Count(first, first[:1]) == flashSize {
		return result, fmt.Errorf("全区读回为 0x%02X，无法确认有效固件", first[0])
	}
	if err := saveImage(destination, first); err != nil {
		return result, fmt.Errorf("保存备份: %w", err)
	}
	result.path = destination
	result.sha256 = fmt.Sprintf("%x", sha256.Sum256(first))
	result.sp = binary.LittleEndian.Uint32(first)
	result.resetVector = binary.LittleEndian.Uint32(first[4:])
	return result, nil
}

type swdJob struct{ exe, dir string }

func prepareSWD(backend string) (swdJob, error) {
	var err error
	if backend == "" {
		backend, err = backendDir()
		if err != nil {
			return swdJob{}, err
		}
	}
	engine, err := filepath.Abs(backend)
	if err != nil {
		return swdJob{}, err
	}
	exe := filepath.Join(engine, "bin", "openocd.exe")
	if _, err := os.Stat(exe); err != nil {
		return swdJob{}, fmt.Errorf("找不到随附的 OpenOCD，请解压整个工具包: %w", err)
	}
	dir, err := os.MkdirTemp("", "py32f071-swd-*")
	if err != nil {
		return swdJob{}, err
	}
	job := swdJob{exe, dir}
	err = stageScripts(filepath.Join(engine, "openocd", "scripts"), dir)
	if err == nil {
		err = job.put("swd-common.cfg", commonConfig)
	}
	if err != nil {
		os.RemoveAll(dir)
		return swdJob{}, fmt.Errorf("准备随附的 OpenOCD 脚本: %w", err)
	}
	return job, nil
}

func (job swdJob) put(name string, data []byte) error {
	return os.WriteFile(filepath.Join(job.dir, name), data, 0600)
}

func (job swdJob) run(ctx context.Context, opts options, config string, extra []string, launch launchBackend) ([]byte, error) {
	mode := "direct"
	if opts.hla {
		mode = "hla"
	}
	args := []string{"-s", ".", "-c", "set reader_mode " + mode, "-c", fmt.Sprintf("set reader_khz %d", opts.khz)}
	args = append(args, extra...)
	return launch(ctx, job.exe, job.dir, append(args, "-f", config))
}

// 让 OpenOCD 通过 ASCII 相对路径加载脚本，应用自身负责打开原始 Unicode 路径。
func stageScripts(source, target string) error {
	for _, rel := range []string{"interface/stlink.cfg", "interface/stlink-hla.cfg", "target/swj-dp.tcl"} {
		data, err := os.ReadFile(filepath.Join(source, filepath.FromSlash(rel)))
		if err != nil {
			return err
		}
		path := filepath.Join(target, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			return err
		}
		if err := os.WriteFile(path, data, 0600); err != nil {
			return err
		}
	}
	return nil
}

func completeLog(log string) bool {
	if strings.Contains(log, "PY32_READ_ERROR:") {
		return false
	}
	for _, line := range strings.Split(log, "\n") {
		if strings.TrimSpace(line) == "PY32_READ_COMPLETE" {
			return true
		}
	}
	return false
}

func saveImage(path string, data []byte) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".py32-read-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, writeErr := f.Write(data)
	if writeErr == nil {
		writeErr = f.Sync()
	}
	if err := errors.Join(writeErr, f.Close()); err != nil {
		return err
	}
	return publishImage(f.Name(), path)
}
