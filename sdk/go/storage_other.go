//go:build !windows

package hub

import (
	"errors"
	"os/exec"
)

var noDPAPI = errors.New("DPAPI requires Windows")

func (l *Link) Save(string) error                { return noDPAPI }
func Load(string, string, string) (*Link, error) { return nil, noDPAPI }
func hide(cmd *exec.Cmd)                         {}
