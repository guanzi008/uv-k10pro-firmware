package main

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

var (
	user32  = syscall.NewLazyDLL("user32.dll")
	gdi32   = syscall.NewLazyDLL("gdi32.dll")
	comdlg  = syscall.NewLazyDLL("comdlg32.dll")
	create  = user32.NewProc("CreateWindowExW")
	defProc = user32.NewProc("DefWindowProcW")
	send    = user32.NewProc("SendMessageW")
	post    = user32.NewProc("PostMessageW")
	setText = user32.NewProc("SetWindowTextW")
	getText = user32.NewProc("GetWindowTextW")
	getLen  = user32.NewProc("GetWindowTextLengthW")
)

const (
	windowTitle = "PY32F071C1BT6 Flash 备份"
	wmCreate    = 0x0001
	wmDestroy   = 0x0002
	wmClose     = 0x0010
	wmCommand   = 0x0111
	wmReadDone  = 0x8001
	chooseID    = 101
	readID      = 102
	writeBLID   = 103
	writeAppID  = 104
	tabStop     = 0x10000
	clientEdge  = 0x200
)

type windowClass struct {
	style                   uint32
	procedure               uintptr
	classExtra, windowExtra int32
	instance, icon, cursor  uintptr
	background              uintptr
	menuName, className     *uint16
}

type windowMessage struct {
	window         uintptr
	message        uint32
	wparam, lparam uintptr
	time           uint32
	x, y           int32
	private        uint32
}

type fileDialog struct {
	size                        uint32
	owner, instance             uintptr
	filter, customFilter        *uint16
	maxCustom, filterIndex      uint32
	file                        *uint16
	maxFile                     uint32
	fileTitle                   *uint16
	maxFileTitle                uint32
	initialDir, title           *uint16
	flags                       uint32
	fileOffset, extensionOffset uint16
	defaultExtension            *uint16
	customData, hook            uintptr
	template                    *uint16
	reserved                    uintptr
	reserved2, flagsEx          uint32
}

type operationResult struct{ status, details string }

type window struct {
	instance, font                              uintptr
	path, speed, hla, choose, read, log, status uintptr
	writeBL, writeApp                           uintptr
	busy                                        bool
	done                                        chan operationResult
}

var ui window

func wide(s string) *uint16 {
	p, _ := syscall.UTF16PtrFromString(strings.ReplaceAll(s, "\x00", ""))
	return p
}

func changeText(hwnd uintptr, value string) {
	setText.Call(hwnd, uintptr(unsafe.Pointer(wide(value))))
}

func fieldText(hwnd uintptr) string {
	n, _, _ := getLen.Call(hwnd)
	buf := make([]uint16, n+1)
	getText.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	return syscall.UTF16ToString(buf)
}

func (w *window) control(kind, title string, style, edge uintptr, x, y, width, height int, parent, id uintptr) uintptr {
	const childVisible = 0x50000000
	h, _, _ := create.Call(edge, uintptr(unsafe.Pointer(wide(kind))), uintptr(unsafe.Pointer(wide(title))),
		childVisible|style, uintptr(x), uintptr(y), uintptr(width), uintptr(height), parent, id, w.instance, 0)
	send.Call(h, 0x0030, w.font, 1) // WM_SETFONT
	return h
}

func (w *window) addControls(hwnd uintptr) bool {
	home, _ := os.UserHomeDir()
	w.control("STATIC", "ST-Link V2  /  SWD  /  片内主 Flash 128 KiB", 0, 0, 16, 14, 680, 22, hwnd, 0)
	w.control("STATIC", "连接目标 GND、PA13（SWDIO）和 PA14（SWCLK），确认目标已上电。", 0, 0, 16, 43, 680, 22, hwnd, 0)
	w.control("STATIC", "保存文件", 0, 0, 16, 82, 76, 22, hwnd, 0)
	w.path = w.control("EDIT", filepath.Join(home, "PY32F071C1BT6-flash.bin"), 0x0080|tabStop, clientEdge, 96, 78, 504, 26, hwnd, 0)
	w.choose = w.control("BUTTON", "选择…", tabStop, 0, 612, 77, 80, 28, hwnd, chooseID)
	w.control("STATIC", "SWD 时钟", 0, 0, 16, 122, 76, 22, hwnd, 0)
	w.speed = w.control("COMBOBOX", "", 0x0003|tabStop, 0, 96, 117, 134, 110, hwnd, 0)
	for _, choice := range []string{"50 kHz", "100 kHz", "400 kHz"} {
		send.Call(w.speed, 0x0143, 0, uintptr(unsafe.Pointer(wide(choice)))) // CB_ADDSTRING
	}
	send.Call(w.speed, 0x014e, 1, 0) // CB_SETCURSEL
	w.hla = w.control("BUTTON", "旧版探针兼容模式（HLA）", 0x0003|tabStop, 0, 250, 118, 230, 25, hwnd, 0)
	w.read = w.control("BUTTON", "开始读取", 0x0001|tabStop, 0, 568, 116, 124, 30, hwnd, readID)
	w.writeBL = w.control("BUTTON", "写入 BL…", tabStop, 0, 96, 154, 134, 30, hwnd, writeBLID)
	w.writeApp = w.control("BUTTON", "写入应用区…", tabStop, 0, 250, 154, 134, 30, hwnd, writeAppID)
	w.control("STATIC", "写前备份整片，写后读回校验。", 0, 0, 410, 159, 282, 24, hwnd, 0)
	w.status = w.control("STATIC", "等待开始。读取时 CPU 会暂时暂停。", 0, 0, 16, 197, 676, 23, hwnd, 0)
	const logStyle = 0x00200000 | 0x0800 | 0x0040 | 0x0004 | tabStop
	w.log = w.control("EDIT", "", logStyle, clientEdge, 16, 225, 676, 226, hwnd, 0)
	return w.path != 0 && w.choose != 0 && w.speed != 0 && w.hla != 0 && w.read != 0 && w.status != 0 && w.log != 0 && w.writeBL != 0 && w.writeApp != 0
}

func chooseFile(hwnd uintptr, initial, title string, save bool) (string, bool) {
	var name [4096]uint16
	utf, _ := syscall.UTF16FromString(initial)
	if len(utf) < len(name) {
		copy(name[:], utf)
	}
	// 筛选字符串由多个 NUL 分隔，末尾以双 NUL 结束。
	filter := []uint16{'B', 'I', 'N', ' ', '(', '*', '.', 'b', 'i', 'n', ')', 0, '*', '.', 'b', 'i', 'n', 0, 0}
	f := fileDialog{owner: hwnd, filter: &filter[0], filterIndex: 1, file: &name[0], maxFile: uint32(len(name)),
		title: wide(title), defaultExtension: wide("bin"), flags: 0x00080000 | 0x0800 | 0x0008}
	f.size = uint32(unsafe.Sizeof(f))
	function := "GetSaveFileNameW"
	if !save {
		function = "GetOpenFileNameW"
		f.flags |= 0x1000 // OFN_FILEMUSTEXIST
	}
	ok, _, _ := comdlg.NewProc(function).Call(uintptr(unsafe.Pointer(&f)))
	return syscall.UTF16ToString(name[:]), ok != 0
}

func (w *window) setBusy(busy bool) {
	w.busy = busy
	enabled := uintptr(1)
	if busy {
		enabled = 0
	}
	for _, control := range []uintptr{w.path, w.speed, w.hla, w.choose, w.read, w.writeBL, w.writeApp} {
		user32.NewProc("EnableWindow").Call(control, enabled)
	}
}

func (w *window) connection(path string) options {
	choice, _, _ := send.Call(w.speed, 0x0147, 0, 0) // CB_GETCURSEL
	speeds := [...]int{50, 100, 400}
	if choice >= uintptr(len(speeds)) {
		choice = 1
	}
	check, _, _ := send.Call(w.hla, 0x00f0, 0, 0) // BM_GETCHECK
	return options{output: path, khz: speeds[choice], hla: check == 1}
}

func (w *window) start(hwnd uintptr, status string, job func() operationResult) {
	w.setBusy(true)
	changeText(w.status, status)
	changeText(w.log, "")
	go func() {
		w.done <- job()
		post.Call(hwnd, wmReadDone, 0, 0)
	}()
}

func (w *window) startRead(hwnd uintptr) {
	opts := w.connection(strings.TrimSpace(fieldText(w.path)))
	w.start(hwnd, "正在连接 ST-Link 并双读 0x08000000–0x0801FFFF……", func() operationResult {
		r, err := readSave(context.Background(), opts, runOpenOCD)
		if err != nil {
			return operationResult{"读取未完成，未生成新的备份文件。", err.Error() + "\n\n" + r.log}
		}
		summary := fmt.Sprintf("%s\nSHA-256  %s\n初始 SP  0x%08X    Reset  0x%08X", r.path, r.sha256, r.sp, r.resetVector)
		return operationResult{"已保存 131,072 字节，两遍读回一致。", summary + "\n\n" + r.log}
	})
}

func (w *window) startWrite(hwnd uintptr, part partition) {
	path, ok := chooseFile(hwnd, "", "选择要写入"+part.name+"的原始 BIN", false)
	if !ok {
		return
	}
	image, err := loadProgram(path, part)
	if err != nil {
		changeText(w.status, "输入文件未通过检查。")
		changeText(w.log, err.Error())
		return
	}
	defaultName := "PY32F071-before-" + part.key + "-" + time.Now().Format("20060102-150405") + ".bin"
	backupPath, ok := chooseFile(hwnd, filepath.Join(filepath.Dir(path), defaultName), "保存写前整片备份", true)
	if !ok {
		return
	}
	text := fmt.Sprintf("写入%s的 0x%08X–0x%08X，共 %d B。\n\n输入：%s\n写前整片备份：%s\n\n写入期间请保持目标供电和探针连接。确认开始？",
		part.name, flashBase+part.start, flashBase+part.start+len(image.data)-1, len(image.data), path, backupPath)
	answer, _, _ := user32.NewProc("MessageBoxW").Call(hwnd, uintptr(unsafe.Pointer(wide(text))), uintptr(unsafe.Pointer(wide("确认分区写入"))), 0x0134)
	if answer != 6 { // IDYES. Default button is No.
		return
	}

	opts := w.connection(backupPath)
	w.start(hwnd, "正在双读备份、写入选定分区并校验整片……", func() operationResult {
		r, err := writeProgram(context.Background(), opts, image, runOpenOCD)
		details := r.log
		if r.backup != "" {
			details = "写前备份  " + r.backup + "\n\n" + details
		}
		if err != nil {
			return operationResult{"写入未完成，请查看日志和写前备份。", err.Error() + "\n\n" + details}
		}
		status := "分区内容已一致，0 页写入。"
		if r.pages != 0 {
			status = fmt.Sprintf("已校验整片，共写入 %d 页。请给目标板重新上电。", r.pages)
		}
		return operationResult{status, "整片 SHA-256  " + r.sha256 + "\n\n" + details}
	})
}

func (w *window) finish() {
	var r operationResult
	select {
	case r = <-w.done:
	default:
		return
	}
	w.setBusy(false)
	changeText(w.status, r.status)
	text := strings.ReplaceAll(r.details, "\r\n", "\n")
	changeText(w.log, strings.ReplaceAll(text, "\n", "\r\n"))
}

func windowProc(hwnd uintptr, msg uint32, wp, lp uintptr) uintptr {
	switch msg {
	case wmCreate:
		if !ui.addControls(hwnd) {
			return ^uintptr(0)
		}
		return 0
	case wmCommand:
		if wp>>16 == 0 && !ui.busy {
			switch wp & 0xffff {
			case chooseID:
				if path, ok := chooseFile(hwnd, fieldText(ui.path), "选择片内 Flash 备份文件", true); ok {
					changeText(ui.path, path)
				}
			case readID:
				ui.startRead(hwnd)
			case writeBLID:
				ui.startWrite(hwnd, blPartition)
			case writeAppID:
				ui.startWrite(hwnd, appPartition)
			}
		}
	case wmReadDone:
		ui.finish()
		return 0
	case wmClose:
		if ui.busy {
			return 0
		}
	case wmDestroy:
		user32.NewProc("PostQuitMessage").Call(0)
		return 0
	}
	ret, _, _ := defProc.Call(hwnd, uintptr(msg), wp, lp)
	return ret
}

func main() {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	ui.instance, _, _ = kernel32.NewProc("GetModuleHandleW").Call(0)
	ui.font, _, _ = gdi32.NewProc("GetStockObject").Call(17) // DEFAULT_GUI_FONT
	ui.done = make(chan operationResult, 1)
	cursor, _, _ := user32.NewProc("LoadCursorW").Call(0, 32512)
	const buttonFaceBrush = 16 // COLOR_BTNFACE + 1
	cls := windowClass{procedure: syscall.NewCallback(windowProc), instance: ui.instance,
		cursor: cursor, background: buttonFaceBrush, className: wide("PY32F071FlashReader")}
	if ok, _, err := user32.NewProc("RegisterClassW").Call(uintptr(unsafe.Pointer(&cls))); ok == 0 {
		showStartupError(err)
		return
	}
	const useDefault = 0x80000000
	const windowStyle = 0x00ca0000 // Caption, system menu and minimize control.
	hwnd, _, err := create.Call(0, uintptr(unsafe.Pointer(cls.className)), uintptr(unsafe.Pointer(wide(windowTitle))),
		windowStyle, useDefault, useDefault, 724, 502, 0, 0, ui.instance, 0)
	if hwnd == 0 {
		showStartupError(err)
		return
	}
	user32.NewProc("ShowWindow").Call(hwnd, 5)
	user32.NewProc("UpdateWindow").Call(hwnd)
	getMessage := user32.NewProc("GetMessageW")
	translate := user32.NewProc("TranslateMessage")
	dispatch := user32.NewProc("DispatchMessageW")
	var msg windowMessage
	for {
		ret, _, _ := getMessage.Call(uintptr(unsafe.Pointer(&msg)), 0, 0, 0)
		if int32(ret) <= 0 {
			return
		}
		if ok, _, _ := user32.NewProc("IsDialogMessageW").Call(hwnd, uintptr(unsafe.Pointer(&msg))); ok != 0 {
			continue
		}
		translate.Call(uintptr(unsafe.Pointer(&msg)))
		dispatch.Call(uintptr(unsafe.Pointer(&msg)))
	}
}

func showStartupError(err error) {
	user32.NewProc("MessageBoxW").Call(0, uintptr(unsafe.Pointer(wide(fmt.Sprint(err)))), uintptr(unsafe.Pointer(wide(windowTitle))), 0x10)
}
