package main

import (
	"os"
	"os/exec"
)

func configureCommand(_ *exec.Cmd) {}

func publishImage(from, to string) error { return os.Link(from, to) }
