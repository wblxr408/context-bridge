package main

import (
	"os/exec"
	"syscall"
)

// The shared entry is a GUI-subsystem process with redirected pipes. Letting
// its compatibility child create a console can outlast Codex's first catalog
// window. The child never needs a terminal, even for root negotiation.
func init() {
	const createNoWindow = 0x08000000
	prepareCompatibility = func(cmd *exec.Cmd) {
		cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: createNoWindow}
	}
}
