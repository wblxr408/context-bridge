package main

import (
	"os/exec"
	"syscall"
)

// The shared entry is a GUI-subsystem process with redirected pipes. Letting
// its compatibility child create a console can outlast Codex's first catalog
// window. The child never needs a terminal, even for root negotiation.
func init() {
	// FindProcess can succeed for an exited process with an outstanding
	// handle. A zero-time wait distinguishes that case without signaling.
	startingPID = func(pid int) bool {
		handle, err := syscall.OpenProcess(syscall.SYNCHRONIZE, false, uint32(pid))
		if err != nil {
			return false
		}
		defer syscall.CloseHandle(handle)
		state, err := syscall.WaitForSingleObject(handle, 0)
		return err == nil && state == syscall.WAIT_TIMEOUT
	}
	const createNoWindow = 0x08000000
	prepareCompatibility = func(cmd *exec.Cmd) {
		cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: createNoWindow}
	}
}
