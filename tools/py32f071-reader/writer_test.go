package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

func sampleImage(part partition, size int) []byte {
	b := bytes.Repeat([]byte{0x63}, size)
	binary.LittleEndian.PutUint32(b, 0x20004000)
	binary.LittleEndian.PutUint32(b[4:], uint32(flashBase+part.start+0x21))
	return b
}

func TestParseAndPlanBothPartitions(t *testing.T) {
	for _, p := range []partition{blPartition, appPartition} {
		t.Run(p.key, func(t *testing.T) {
			dump := bytes.Repeat([]byte{0x77}, flashSize)
			slice := sampleImage(p, 257)
			copy(dump[p.start:], slice)
			full, err := parseProgram(dump, p)
			if err != nil || !bytes.Equal(full.data, dump[p.start:p.end]) {
				t.Fatalf("whole-image slice failed: %v", err)
			}
			program, err := parseProgram(slice, p)
			if err != nil {
				t.Fatal(err)
			}
			before := bytes.Repeat([]byte{0xf4}, flashSize)
			want := bytes.Clone(before)
			copy(want[p.start:], slice)
			expected, plan, pages := makeWritePlan(before, program)
			if !bytes.Equal(want, expected) || pages != 2 {
				t.Fatal("partial page or other partition changed")
			}
			lines := strings.Split(strings.TrimSpace(string(plan)), "\n")
			for i, line := range lines {
				fields := strings.Fields(line)
				if len(fields) != 65 || fields[0] != fmt.Sprintf("0x%08x", flashBase+p.start+i*flashPage) {
					t.Fatalf("wrong page address in %s", line)
				}
			}
			wrong := blPartition
			if p == wrong {
				wrong = appPartition
			}
			if _, err := parseProgram(slice, wrong); err == nil {
				t.Fatal("accepted other partition's reset vector")
			}
			if _, err := parseProgram(bytes.Repeat([]byte{0xff}, 512), p); err == nil {
				t.Fatal("accepted erased data as program")
			}
		})
	}
}

func TestWriteCommitsBackupBeforeDestructivePhase(t *testing.T) {
	for _, variant := range []string{"bl", "app", "already-matches", "no-backup", "after-mismatch", "write-failed"} {
		t.Run(variant, func(t *testing.T) {
			opts := fixture(t)
			part := appPartition
			if variant == "bl" {
				part = blPartition
			}
			program := programImage{part: part, data: sampleImage(part, 91)}
			before := bytes.Repeat([]byte{0xe9}, flashSize)
			before[flashSize-1] = 0x27
			if variant == "already-matches" {
				copy(before[part.start:], program.data)
			}
			want := bytes.Clone(before)
			copy(want[part.start:], program.data)
			calls := 0
			launch := func(_ context.Context, _, dir string, args []string) ([]byte, error) {
				calls++
				put := func(name string, contents []byte) {
					t.Helper()
					if err := os.WriteFile(filepath.Join(dir, name), contents, 0600); err != nil {
						t.Fatal(err)
					}
				}
				if args[len(args)-1] == "read-flash.cfg" {
					if variant == "no-backup" {
						return []byte("No target"), errors.New("connection failed")
					}
					put("pass1.bin", before)
					put("pass2.bin", before)
					return []byte("PY32_READ_COMPLETE\n"), nil
				}
				if args[len(args)-1] != "write-flash.cfg" || args[len(args)-3] != "set writer_region "+part.key {
					t.Fatal(args)
				}
				data, err := os.ReadFile(opts.output)
				if err != nil || !bytes.Equal(data, before) {
					t.Fatal("write launched before durable backup")
				}
				plan, err := os.ReadFile(filepath.Join(dir, "write-plan.txt"))
				if err != nil {
					t.Fatal(err)
				}
				actual := bytes.Clone(data)
				for _, line := range strings.Split(strings.TrimSpace(string(plan)), "\n") {
					fields := strings.Fields(line)
					address, err := strconv.ParseUint(fields[0], 0, 32)
					offset := int(address) - flashBase
					if err != nil || offset < part.start || offset+flashPage > part.end || offset%flashPage != 0 {
						t.Fatal("out-of-partition page")
					}
					for i, item := range fields[1:] {
						word, err := strconv.ParseUint(item, 0, 32)
						if err != nil {
							t.Fatal(err)
						}
						binary.LittleEndian.PutUint32(actual[offset+i*4:], uint32(word))
					}
				}
				if !bytes.Equal(actual, want) {
					t.Fatal("plan does not preserve all other bytes")
				}
				if variant == "write-failed" {
					return []byte("PY32_WRITE_STARTED\nPY32_WRITE_ERROR: failure"), errors.New("failed")
				}
				if variant == "after-mismatch" {
					actual[flashSize-1] ^= 1
				}
				put("after.bin", actual)
				return []byte("PY32_WRITE_STARTED\nPY32_WRITE_COMPLETE\n"), nil
			}
			got, err := writeProgram(context.Background(), opts, program, launch)
			if variant == "no-backup" {
				if calls != 1 || err == nil || got.backup != "" {
					t.Fatal(calls, err, got)
				}
				return
			}
			if got.backup != opts.output {
				t.Fatal("backup path not reported")
			}
			failed := variant == "after-mismatch" || variant == "write-failed"
			if (err != nil) != failed {
				t.Fatal(err)
			}
			if !failed && got.sha256 != imageHash(want) {
				t.Fatal("whole-Flash digest wrong")
			}
			if variant == "already-matches" && (calls != 1 || got.pages != 0) {
				t.Fatal("redundant write")
			}
		})
	}
}

func TestTclWriterPartitionAndProtection(t *testing.T) {
	interpreter, err := exec.LookPath("tclsh")
	if err != nil {
		t.Skip("tclsh not installed")
	}
	// Mock every SWD operation. A Flash write can affect only the chosen page, and
	// the model enforces the PER/PG/PGSTRT ordering around that page.
	const emulator = `
rename source _source
proc source {name} {
    if {$name eq "swd-common.cfg" || $name eq "flash-f071.cfg"} { uplevel #0 [list _source $name] }
}
proc transport {args} {}
proc swj_newdap {args} {}
proc dap {args} {}
proc target {args} {}
proc adapter {args} {}
proc reset_config {args} {}
proc gdb {args} {}
proc tcl {args} {}
proc telnet {args} {}
proc init {} {}
proc poll {} {}
proc echo {text} { puts $text }
proc shutdown {args} {}
proc sleep {ms} {}
proc py32f071.cpu {arg} { return $::state }
proc halt {ms} { set ::state halted }
proc resume {} { set ::state running; puts "TRACE:resume" }
set ::sr 0
set ::cr 0xc0000000
set ::loaded 0
proc read_memory {address width count} {
    switch -- [format %08x $address] {
        e000ed00 { return {0x410cc601} }
        40022010 { return [list $::sr] }
        40022014 { return [list $::cr] }
        40022020 { return [list $::rdp] }
        40022024 { return [list $::sdk] }
        4002202c { return [list $::wrp] }
        40021000 { return {0x500} }
        40021004 { return {0x8000} }
        1fff32d8 { return {0x01b0b4b4} }
        1fff32e0 { return {0x06c000b4} }
        1fff32e8 { return {0x14820} }
        1fff32f8 { return {0x12c05dc0} }
        default { return {0} }
    }
}
proc dump_image {name address length} {
    if {$address ne "0x08000000" || $length ne "0x20000"} {error "not a full Flash check"}
    set fd [open $name wb]
    if {$::changed_before && $name eq "current.bin"} { puts -nonewline $fd "data-changed" } else { puts -nonewline $fd "original" }
    close $fd
}
proc mww {address value} {
    set address [expr {$address+0}]
    if {$address == 0x4002200c || ($address >= 0x40022020 && $address <= 0x4002202c)} {error "attempted option write"}
    if {$address == 0x40022008 && $value == 0xcdef89ab} {set ::cr [expr {$::cr & 0x7fffffff}]}
    if {$address == 0x40022010} {set ::sr 0}
    if {$address == 0x40022014} {
        if {$value & 0x08020804} {error "unsafe erase or option bit"}
        set ::cr $value
    }
    if {$address >= 0x08000000 && $address < 0x08020000} {
        if {$address == $::page && ($::cr & 2)} {
            puts "TRACE:erase"
            set ::sr [expr {$::fail_erase ? 0x10 : 1}]
        } elseif {$address == $::page + 252 && ($::cr & 0x80001) == 0x80001 && $::loaded == 63} {
            puts "TRACE:program"
            set ::sr 1
        } else { error "unexpected Flash write" }
    }
}
proc write_memory {address width words} {
    if {$address != $::page || $width != 32 || [llength $words] != 63 || ($::cr & 0x80001) != 1} {error "unexpected page-buffer writes"}
    set ::loaded [llength $words]
}
`
	for _, scenario := range []struct {
		name, region, extra string
		page                int
		trace               []string
		ok                  bool
	}{
		{"bl-last", "bl", "", 0x08001f00, []string{"erase", "program"}, true},
		{"app-first", "app", "", 0x08002000, []string{"erase", "program"}, true},
		{"crosses-into-app", "bl", "", 0x08002000, nil, false},
		{"crosses-into-bl", "app", "", 0x08001f00, nil, false},
		{"protected-read", "app", "set rdp 0x55", 0x08002000, []string{"resume"}, false},
		{"protected-sector", "app", "set wrp 0xfffd", 0x08002000, []string{"resume"}, false},
		{"protected-sdk", "app", "set sdk 0x0202", 0x08002000, []string{"resume"}, false},
		{"different-chip-content", "app", "set changed_before 1", 0x08002000, []string{"resume"}, false},
		{"erase-failure", "app", "set fail_erase 1", 0x08002000, []string{"erase"}, false},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			dir := t.TempDir()
			for name, data := range map[string][]byte{
				"swd-common.cfg": commonConfig, "flash-f071.cfg": flashConfig,
				"prewrite.bin":   []byte("original"),
				"write-plan.txt": []byte(fmt.Sprintf("0x%08x%s\n", scenario.page, strings.Repeat(" 0x01234567", 64))),
			} {
				if err := os.WriteFile(filepath.Join(dir, name), data, 0600); err != nil {
					t.Fatal(err)
				}
			}
			setup := fmt.Sprintf("\nset reader_mode direct; set reader_khz 100; set state running; set rdp 0xaa; set wrp 0xffff; set sdk 31; set changed_before 0; set fail_erase 0; set page 0x%08x; set writer_region %s\n%s\n", scenario.page, scenario.region, scenario.extra)
			cmd := exec.Command(interpreter)
			cmd.Dir = dir
			cmd.Stdin = strings.NewReader(emulator + setup + string(writerConfig))
			log, err := cmd.CombinedOutput()
			var trace []string
			for _, line := range strings.Split(string(log), "\n") {
				if v, ok := strings.CutPrefix(strings.TrimSpace(line), "TRACE:"); ok {
					trace = append(trace, v)
				}
			}
			if err != nil || !reflect.DeepEqual(trace, scenario.trace) || writeCompleted(string(log)) != scenario.ok {
				t.Fatalf("unexpected Tcl trace: %s (%v)", log, err)
			}
		})
	}
}
