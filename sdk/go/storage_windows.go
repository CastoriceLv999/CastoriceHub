package hub

import (
	"encoding/json"
	"os"
	"os/exec"
	"runtime"
	"syscall"
	"unsafe"
)

type blob struct {
	size uint32
	data *byte
}

func protect(data []byte, decrypt bool) ([]byte, error) {
	if len(data) == 0 || len(data) > 16384 {
		return nil, ErrProtocol
	}
	op := "CryptProtectData"
	if decrypt {
		op = "CryptUnprotectData"
	}
	fn := syscall.NewLazyDLL("crypt32.dll").NewProc(op)
	src := blob{uint32(len(data)), &data[0]}
	var out blob
	ok, _, e := fn.Call(uintptr(unsafe.Pointer(&src)), 0, 0, 0, 0, 1, uintptr(unsafe.Pointer(&out)))
	runtime.KeepAlive(data)
	if ok == 0 {
		return nil, e
	}
	defer syscall.LocalFree(syscall.Handle(unsafe.Pointer(out.data)))
	buf := unsafe.Slice(out.data, int(out.size))
	defer clear(buf)
	return append([]byte(nil), buf...), nil
}

// Save writes an atomic, current-user DPAPI envelope at a caller-owned path.
func (l *Link) Save(path string) error {
	data, e := json.Marshal(l.record)
	if e != nil {
		return e
	}
	defer clear(data)
	sealed, e := protect(data, false)
	if e != nil {
		return e
	}
	return atomicWrite(path, sealed)
}
func Load(path, root, client string) (*Link, error) {
	sealed, e := os.ReadFile(path)
	if e != nil {
		return nil, e
	}
	raw, e := protect(sealed, true)
	if e != nil {
		return nil, e
	}
	defer clear(raw)
	return Restore(root, client, raw)
}
func hide(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
}
