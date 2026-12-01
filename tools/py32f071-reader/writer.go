package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/binary"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const (
	flashBase = 0x08000000
	appStart  = 0x2000
	flashPage = 256
)

//go:embed write-flash.cfg
var writerConfig []byte

//go:embed flash-f071.cfg
var flashConfig []byte

type partition struct {
	key, name  string
	start, end int
}

var (
	blPartition  = partition{"bl", "BL", 0, appStart}
	appPartition = partition{"app", "应用区", appStart, flashSize}
)

type programImage struct {
	part partition
	data []byte
}

type writeReport struct {
	backup, sha256, log string
	pages               int
}

func loadProgram(path string, part partition) (programImage, error) {
	if !strings.EqualFold(filepath.Ext(path), ".bin") {
		return programImage{}, fmt.Errorf("请选择原始 BIN 或本工具提取的整片 BIN")
	}
	info, err := os.Stat(path)
	if err != nil {
		return programImage{}, err
	}
	if !info.Mode().IsRegular() || info.Size() > flashSize {
		return programImage{}, fmt.Errorf("输入须为不大于 128 KiB 的 BIN 文件")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return programImage{}, err
	}
	return parseProgram(data, part)
}

func parseProgram(data []byte, part partition) (programImage, error) {
	if part != blPartition && part != appPartition {
		return programImage{}, fmt.Errorf("不支持的 Flash 分区")
	}
	if len(data) == flashSize {
		data = data[part.start:part.end]
	}
	if len(data) < 8 || len(data) > part.end-part.start {
		return programImage{}, fmt.Errorf("%s镜像长度 %d B，允许 8–%d B 或整片 131,072 B", part.name, len(data), part.end-part.start)
	}
	sp := binary.LittleEndian.Uint32(data)
	reset := binary.LittleEndian.Uint32(data[4:])
	entry := reset &^ 1
	start := uint32(flashBase + part.start)
	if sp <= 0x20000000 || sp > 0x20004000 || sp%4 != 0 || reset&1 == 0 ||
		entry < start || entry-start >= uint32(len(data)) {
		return programImage{}, fmt.Errorf("%s向量表与写入地址不符，SP=0x%08X，Reset=0x%08X。请选择该区的原始 BIN", part.name, sp, reset)
	}
	return programImage{part, data}, nil
}

func makeWritePlan(before []byte, image programImage) ([]byte, []byte, int) {
	expected := bytes.Clone(before)
	copy(expected[image.part.start:image.part.end], image.data)
	var plan bytes.Buffer
	pages := 0
	for offset := image.part.start; offset < image.part.end; offset += flashPage {
		page := expected[offset : offset+flashPage]
		if bytes.Equal(page, before[offset:offset+flashPage]) {
			continue
		}
		pages++
		fmt.Fprintf(&plan, "0x%08x", flashBase+offset)
		for i := 0; i < flashPage; i += 4 {
			fmt.Fprintf(&plan, " 0x%08x", binary.LittleEndian.Uint32(page[i:]))
		}
		plan.WriteByte('\n')
	}
	return expected, plan.Bytes(), pages
}

func writeProgram(ctx context.Context, opts options, image programImage, launch launchBackend) (writeReport, error) {
	var result writeReport
	var err error
	image, err = parseProgram(image.data, image.part)
	if err != nil {
		return result, err
	}
	backup, err := readSave(ctx, opts, launch)
	result.log = "写前双读\r\n" + backup.log
	if err != nil {
		return result, fmt.Errorf("写前整片备份未完成: %w", err)
	}
	result.backup = backup.path
	before, err := os.ReadFile(backup.path)
	if err != nil {
		return result, err
	}
	if len(before) != flashSize || imageHash(before) != backup.sha256 {
		return result, fmt.Errorf("整片备份发生变化，无法开始写入")
	}
	expected, plan, pages := makeWritePlan(before, image)
	result.pages = pages
	if pages == 0 {
		result.sha256 = backup.sha256
		return result, nil
	}
	job, err := prepareSWD(opts.backend)
	if err != nil {
		return result, err
	}
	defer os.RemoveAll(job.dir)
	for _, input := range []struct {
		name string
		data []byte
	}{
		{"write-flash.cfg", writerConfig}, {"flash-f071.cfg", flashConfig}, {"prewrite.bin", before}, {"write-plan.txt", plan},
	} {
		if err := job.put(input.name, input.data); err != nil {
			return result, err
		}
	}
	ctx, cancel := context.WithTimeout(ctx, 8*time.Minute)
	defer cancel()
	log, err := job.run(ctx, opts, "write-flash.cfg", []string{"-c", "set writer_region " + image.part.key}, launch)
	result.log += "\r\n分区写入与整片读回\r\n" + string(log)
	if ctx.Err() != nil {
		return result, fmt.Errorf("写入中断或超时，目标可能已部分改写: %w", ctx.Err())
	}
	if err != nil || !writeCompleted(string(log)) {
		if strings.Contains(string(log), "PY32_WRITE_STARTED") {
			return result, fmt.Errorf("分区写入未完成，部分页可能已改写，请查看日志和写前备份")
		}
		return result, fmt.Errorf("分区写入检查未通过，请查看日志")
	}
	after, err := os.ReadFile(filepath.Join(job.dir, "after.bin"))
	if err != nil {
		return result, fmt.Errorf("写后整片读回失败: %w", err)
	}
	if !bytes.Equal(after, expected) {
		return result, fmt.Errorf("写后整片与计划不一致，保留写前备份")
	}
	result.sha256 = imageHash(after)
	return result, nil
}

func writeCompleted(log string) bool {
	if strings.Contains(log, "PY32_WRITE_ERROR:") {
		return false
	}
	for _, line := range strings.Split(log, "\n") {
		if strings.TrimSpace(line) == "PY32_WRITE_COMPLETE" {
			return true
		}
	}
	return false
}

func imageHash(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }
