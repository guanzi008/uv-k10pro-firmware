package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func fixture(t *testing.T) options {
	t.Helper()
	dir := t.TempDir()
	backend := filepath.Join(dir, "OpenOCD")
	if err := os.MkdirAll(filepath.Join(backend, "bin"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(backend, "bin", "openocd.exe"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	for _, rel := range []string{"interface/stlink.cfg", "interface/stlink-hla.cfg", "target/swj-dp.tcl"} {
		path := filepath.Join(backend, "openocd", "scripts", filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(rel), 0600); err != nil {
			t.Fatal(err)
		}
	}
	return options{output: filepath.Join(dir, "固件备份.bin"), backend: backend, khz: 50, hla: true}
}

func TestSaveOnlyIdenticalFullReads(t *testing.T) {
	opts := fixture(t)
	image := bytes.Repeat([]byte{0xa5, 0x5a, 0, 1}, flashSize/4)
	called := 0
	launch := func(_ context.Context, exe, dir string, args []string) ([]byte, error) {
		called++
		want := []string{"-s", ".", "-c", "set reader_mode hla", "-c", "set reader_khz 50", "-f", "read-flash.cfg"}
		if !reflect.DeepEqual(args, want) || filepath.Base(exe) != "openocd.exe" {
			t.Fatalf("unexpected backend %q %v", exe, args)
		}
		data, err := os.ReadFile(filepath.Join(dir, "read-flash.cfg"))
		if err != nil || !bytes.Equal(data, readerConfig) {
			t.Fatalf("missing embedded command path: %v", err)
		}
		if shared, err := os.ReadFile(filepath.Join(dir, "swd-common.cfg")); err != nil || !bytes.Equal(shared, commonConfig) {
			t.Fatalf("missing shared SWD config: %v", err)
		}
		for _, rel := range []string{"interface/stlink.cfg", "interface/stlink-hla.cfg", "target/swj-dp.tcl"} {
			data, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(rel)))
			if err != nil || string(data) != rel {
				t.Fatalf("missing staged script %s: %v", rel, err)
			}
		}
		for _, p := range []string{"pass1.bin", "pass2.bin"} {
			if err := os.WriteFile(filepath.Join(dir, p), image, 0600); err != nil {
				t.Fatal(err)
			}
		}
		return []byte("PY32_CPUID=0x410CC601\r\nPY32_READ_COMPLETE\r\n"), nil
	}
	got, err := readSave(context.Background(), opts, launch)
	if err != nil || got.sha256 != fmt.Sprintf("%x", sha256.Sum256(image)) || got.path != opts.output {
		t.Fatalf("unexpected result %+v: %v", got, err)
	}
	data, err := os.ReadFile(opts.output)
	if err != nil || !bytes.Equal(data, image) {
		t.Fatalf("readback was changed: %v", err)
	}
	if _, err := readSave(context.Background(), opts, launch); !errors.Is(err, os.ErrExist) || called != 1 {
		t.Fatalf("existing file did not stop new read: %v", err)
	}
}

func TestRejectFailedReads(t *testing.T) {
	for _, scenario := range []string{"backend", "no-marker", "protected", "short", "mismatch", "uniform", "cancel"} {
		t.Run(scenario, func(t *testing.T) {
			opts := fixture(t)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			launch := func(_ context.Context, _, dir string, _ []string) ([]byte, error) {
				shadow := make([]byte, flashSize)
				shadow[0] = 1
				other := bytes.Clone(shadow)
				log := "PY32_READ_COMPLETE\n"
				var err error
				switch scenario {
				case "backend":
					err = errors.New("probe error")
				case "no-marker":
					log = "OpenOCD exited"
				case "protected":
					log += "PY32_READ_ERROR: target denied access"
				case "short":
					other = other[:len(other)-1]
				case "mismatch":
					other[60] = 5
				case "uniform":
					shadow[0], other[0] = 0, 0
				case "cancel":
					cancel()
				}
				if e := os.WriteFile(filepath.Join(dir, "pass1.bin"), shadow, 0600); e != nil {
					t.Fatal(e)
				}
				if e := os.WriteFile(filepath.Join(dir, "pass2.bin"), other, 0600); e != nil {
					t.Fatal(e)
				}
				return []byte(log), err
			}
			result, err := readSave(ctx, opts, launch)
			if err == nil || result.log == "" {
				t.Fatalf("expected failure with retained diagnostic log: %+v %v", result, err)
			}
			if _, exist := os.Stat(opts.output); !errors.Is(exist, os.ErrNotExist) {
				t.Fatalf("incomplete data was published: %v", exist)
			}
		})
	}
}

func TestAtomicPublishPreservesAnExistingBackup(t *testing.T) {
	path := filepath.Join(t.TempDir(), "existing.bin")
	if err := os.WriteFile(path, []byte{1, 2, 3}, 0600); err != nil {
		t.Fatal(err)
	}
	if err := saveImage(path, []byte{4, 5, 6}); err == nil {
		t.Fatal("existing file was overwritten during publish")
	}
	data, err := os.ReadFile(path)
	if err != nil || !bytes.Equal(data, []byte{1, 2, 3}) {
		t.Fatalf("existing backup not preserved: %v", err)
	}
}

func TestOpenOCDCommandSequence(t *testing.T) {
	interpreter, err := exec.LookPath("tclsh")
	if err != nil {
		t.Skip("tclsh not installed")
	}
	const hooks = `
proc find {name} {return $name}
proc source {config_name} {if {![string match "*.cfg" $config_name] && $config_name ne "target/swj-dp.tcl"} {error "unexpected source"}}
proc transport {args} {}
proc swj_newdap {args} {}
proc dap {args} {}
proc target {args} {}
proc adapter {args} {}
proc reset_config {state} {if {$state ne "none"} {error "target reset enabled"}}
proc gdb {args} {}
proc tcl {args} {}
proc telnet {args} {}
proc py32f071.cpu {command} {return $::start_state}
proc init {} {puts "TRACE:init"}
proc poll {} {puts "TRACE:poll"}
proc halt {ms} {puts "TRACE:halt"}
proc resume {} {puts "TRACE:resume"}
proc read_memory {addr bits count} {
    if {$addr ne "0xe000ed00" || $bits ne "32" || $count ne "1"} {error "unexpected read"}
    puts "TRACE:cpuid"
    return [list $::cpu_id]
}
proc dump_image {filename address size} {
    if {$address ne "0x08000000" || $size ne "0x20000"} {error "wrong flash window"}
    puts "TRACE:$filename"
    if {$::fail_read && $filename eq "pass2.bin"} {error "read denied"}
}
proc echo {message} {puts $message}
proc shutdown {args} {puts "TRACE:shutdown$args"}
`
	for _, scenario := range []struct {
		name, setup, trace string
		complete           bool
	}{
		{"running", "set start_state running; set cpu_id 0x410cc601; set fail_read 0", "init,poll,halt,cpuid,pass1.bin,pass2.bin,resume,shutdown", true},
		{"halted", "set start_state halted; set cpu_id 0x410cc601; set fail_read 0", "init,poll,cpuid,pass1.bin,pass2.bin,shutdown", true},
		{"wrong-core", "set start_state running; set cpu_id 0x410fc241; set fail_read 0", "init,poll,halt,cpuid,resume,shutdownerror", false},
		{"second-read-failed", "set start_state running; set cpu_id 0x410cc601; set fail_read 1", "init,poll,halt,cpuid,pass1.bin,pass2.bin,resume,shutdownerror", false},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			cmd := exec.Command(interpreter)
			cmd.Stdin = strings.NewReader(hooks + "\nset reader_mode direct; set reader_khz 100\n" + scenario.setup + "\n" + string(commonConfig) + "\n" + string(readerConfig))
			log, err := cmd.CombinedOutput()
			var events []string
			for _, line := range strings.Split(string(log), "\n") {
				if v, ok := strings.CutPrefix(strings.TrimSpace(line), "TRACE:"); ok {
					events = append(events, v)
				}
			}
			if err != nil || strings.Join(events, ",") != scenario.trace || completeLog(string(log)) != scenario.complete {
				t.Fatalf("unexpected Tcl trace: %s (%v)", log, err)
			}
		})
	}
}
