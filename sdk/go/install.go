package hub

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"time"
)

// Store manages a single release channel. Keep stable and preview installations
// in distinct directories so each channel retains its own downgrade watermark.
type Store struct {
	Dir     string
	Preview bool
}
type Installation struct{ Version, Edition, Directory string }
type selection struct {
	Current, Previous, Highest string
	Published                  int64
	Index                      string
}
type Status struct {
	Ready, Managed                         bool
	InUse                                  bool `json:"in_use"`
	Owner, Edition, Version, Origin, Error string
	Leases                                 int
}

func atomicWrite(path string, data []byte) error {
	dir := filepath.Dir(path)
	if e := os.MkdirAll(dir, 0700); e != nil {
		return e
	}
	temp, e := os.CreateTemp(dir, ".next-*")
	if e != nil {
		return e
	}
	defer os.Remove(temp.Name())
	_, e = temp.Write(data)
	if e == nil {
		e = temp.Sync()
	}
	ce := temp.Close()
	if e != nil {
		return e
	}
	if ce != nil {
		return ce
	}
	return os.Rename(temp.Name(), path)
}
func (s Store) pointer() string { return filepath.Join(s.Dir, "active.json") }
func (s Store) state() (selection, error) {
	var st selection
	if !filepath.IsAbs(s.Dir) {
		return st, ErrUntrusted
	}
	raw, e := read(s.pointer(), 4096)
	if errors.Is(e, os.ErrNotExist) {
		return st, nil
	}
	if e != nil {
		return st, e
	}
	if json.Unmarshal(raw, &st) != nil || !id32.MatchString(st.Current) || !versionAllowed(st.Highest, s.Preview) || !digestID.MatchString(st.Index) {
		return st, ErrUntrusted
	}
	return st, nil
}
func (s Store) lock() (func(), error) {
	if !filepath.IsAbs(s.Dir) {
		return nil, ErrUntrusted
	}
	if e := os.MkdirAll(s.Dir, 0700); e != nil {
		return nil, e
	}
	lock := filepath.Join(s.Dir, ".changing")
	if e := os.Mkdir(lock, 0700); e != nil {
		return nil, ErrBusy
	}
	return func() { _ = os.Remove(lock) }, nil
}

// Recheck the complete signed inventory before every launch, including a rollback.
// Previously installed versions remain usable after the download index expires.
func (s Store) verify(id string) (Installation, error) {
	var zero Installation
	if id == "" {
		return zero, os.ErrNotExist
	}
	if !id32.MatchString(id) {
		return zero, ErrUntrusted
	}
	dir := filepath.Join(s.Dir, id)
	r, e := releaseFiles(dir, 0, s.Preview)
	if e != nil {
		return zero, e
	}
	tree := filepath.Join(dir, "app")
	raw, e := read(filepath.Join(tree, "hub.json"), 2<<20)
	if e != nil {
		return zero, e
	}
	var t Target
	for _, candidate := range r.meta.Targets {
		if candidate.Manifest == digest(raw) {
			t = candidate
		}
	}
	m, e := inventory(raw, t, r.Version())
	if e != nil {
		return zero, e
	}
	m.Files["hub.json"] = t.Manifest
	var total int64
	e = filepath.WalkDir(tree, func(path string, d fs.DirEntry, e error) error {
		if e != nil {
			return e
		}
		if d.Type()&os.ModeSymlink != 0 {
			return ErrUntrusted
		}
		if d.IsDir() {
			return nil
		}
		name, e := filepath.Rel(tree, path)
		if e != nil {
			return e
		}
		name = filepath.ToSlash(name)
		sum, ok := m.Files[name]
		if !ok || !d.Type().IsRegular() {
			return ErrUntrusted
		}
		file, e := os.Open(path)
		if e != nil {
			return e
		}
		defer file.Close()
		hash := sha256.New()
		n, e := io.Copy(hash, io.LimitReader(file, t.Expanded-total+1))
		total += n
		if e != nil || total > t.Expanded || hex.EncodeToString(hash.Sum(nil)) != sum {
			return ErrUntrusted
		}
		delete(m.Files, name)
		return nil
	})
	if e != nil {
		return zero, e
	}
	if len(m.Files) != 0 || total != t.Expanded {
		return zero, ErrUntrusted
	}
	return Installation{r.Version(), t.Edition, tree}, nil
}

func (s Store) Current() (Installation, error) {
	st, e := s.state()
	if e != nil {
		return Installation{}, e
	}
	return s.verify(st.Current)
}
func (s Store) Check(r *Release) (bool, error) {
	if r == nil {
		return false, ErrUntrusted
	}
	verified, e := verify(r.raw, r.sig, signatureKey(), time.Now().Unix(), s.Preview)
	if e != nil {
		return false, e
	}
	st, e := s.state()
	if e != nil {
		return false, e
	}
	if st.Current == "" {
		return true, nil
	}
	if compareVersion(verified.Version(), st.Highest) < 0 || verified.meta.Published < st.Published ||
		(verified.meta.Published == st.Published && digest(verified.raw) != st.Index) {
		return false, ErrUntrusted
	}
	current, e := s.Current()
	if e != nil {
		return true, e
	}
	return compareVersion(verified.Version(), current.Version) > 0, nil
}

func run(ctx context.Context, app Installation, action string) (Status, error) {
	var result Status
	cmd := exec.CommandContext(ctx, filepath.Join(app.Directory, "CastoriceHub.exe"), action)
	cmd.Dir = app.Directory
	hide(cmd)
	out, e := cmd.Output()
	if len(out) > 8192 || json.Unmarshal(out, &result) != nil {
		if e != nil {
			return result, e
		}
		return result, ErrProtocol
	}
	if e != nil && (result.Error == "hub_in_use" || result.Error == "exit_from_desktop_tray") {
		return result, ErrBusy
	}
	return result, e
}

// Wake never takes ownership of another application's existing hub.
func (s Store) Wake(ctx context.Context) (Status, error) {
	unlock, e := s.lock()
	if e != nil {
		return Status{}, e
	}
	defer unlock()
	app, e := s.Current()
	if e != nil {
		return Status{}, e
	}
	st, e := run(ctx, app, "managed-start")
	if e == nil && !st.Ready {
		return st, ErrProtocol
	}
	return st, e
}

func (s Store) switchTo(ctx context.Context, old, next selection) (Installation, error) {
	var zero Installation
	target, e := s.verify(next.Current)
	if e != nil {
		return zero, e
	}
	// Only the verified new binary may ask a managed, idle service to stop.
	st, e := run(ctx, target, "stop-if-idle")
	if e != nil {
		return zero, e
	}
	if st.Ready {
		return zero, ErrBusy
	}
	restore := func(cause error) (Installation, error) {
		cleanup, cancel := context.WithTimeout(context.Background(), 100*time.Second)
		defer cancel()
		_, _ = run(cleanup, target, "stop-if-idle")
		if old.Current != "" {
			previous, err := s.verify(old.Current)
			if err == nil {
				_, err = run(cleanup, previous, "managed-start")
			}
			if err != nil {
				return zero, fmt.Errorf("activation failed: %w, previous start failed: %v", cause, err)
			}
		}
		return zero, cause
	}
	st, e = run(ctx, target, "managed-start")
	if e != nil {
		return restore(e)
	}
	if !st.Ready || !st.Managed || st.Version != target.Version || st.Edition != target.Edition {
		return restore(ErrProtocol)
	}
	data, _ := json.Marshal(next)
	if e = atomicWrite(s.pointer(), data); e != nil {
		return restore(e)
	}
	return target, nil
}
func (s Store) Install(ctx context.Context, r *Release, edition, path string) (Installation, error) {
	var zero Installation
	if r == nil {
		return zero, ErrUntrusted
	}
	r, e := verify(r.raw, r.sig, signatureKey(), time.Now().Unix(), s.Preview)
	if e != nil {
		return zero, e
	}
	t, e := r.Target(edition)
	if e != nil {
		return zero, e
	}
	unlock, e := s.lock()
	if e != nil {
		return zero, e
	}
	defer unlock()
	st, e := s.state()
	if e != nil {
		return zero, e
	}
	if st.Current != "" && (compareVersion(r.Version(), st.Highest) < 0 || r.meta.Published < st.Published ||
		(r.meta.Published == st.Published && digest(r.raw) != st.Index)) {
		return zero, ErrUntrusted
	}
	f, e := os.Open(path)
	if e != nil {
		return zero, e
	}
	defer f.Close()
	id := NewID()
	dir := filepath.Join(s.Dir, id)
	if e = os.Mkdir(dir, 0700); e != nil {
		return zero, e
	}
	// Only remove this call's new, unactivated staging folder.
	discard := true
	defer func() {
		if discard {
			_ = os.RemoveAll(dir)
		}
	}()
	if e = extract(ctx, f, t, r.Version(), filepath.Join(dir, "app")); e != nil {
		return zero, e
	}
	if e = atomicWrite(filepath.Join(dir, "index.json"), r.raw); e != nil {
		return zero, e
	}
	if e = atomicWrite(filepath.Join(dir, "index.json.sig"), r.sig); e != nil {
		return zero, e
	}
	next := selection{id, st.Current, r.Version(), r.meta.Published, digest(r.raw)}
	app, err := s.switchTo(ctx, st, next)
	discard = errors.Is(err, ErrBusy)
	return app, err
}

// Rollback is an explicit user operation. Keep the anti-downgrade watermark.
func (s Store) Rollback(ctx context.Context) (Installation, error) {
	unlock, e := s.lock()
	if e != nil {
		return Installation{}, e
	}
	defer unlock()
	st, e := s.state()
	if e != nil {
		return Installation{}, e
	}
	if st.Previous == "" {
		return Installation{}, os.ErrNotExist
	}
	next := st
	next.Current, next.Previous = st.Previous, st.Current
	return s.switchTo(ctx, st, next)
}

type progressWriter struct {
	n, total int64
	cb       func(int64, int64)
}

func (p *progressWriter) Write(b []byte) (int, error) {
	p.n += int64(len(b))
	if p.cb != nil {
		p.cb(p.n, p.total)
	}
	return len(b), nil
}
func (s Store) Update(ctx context.Context, base string, r *Release, edition string, progress func(int64, int64)) (Installation, error) {
	if r == nil {
		return Installation{}, ErrUntrusted
	}
	verified, e := verify(r.raw, r.sig, signatureKey(), time.Now().Unix(), s.Preview)
	if e != nil {
		return Installation{}, e
	}
	t, e := verified.Target(edition)
	if e != nil {
		return Installation{}, e
	}
	resp, e := fetch(ctx, base, t.Name)
	if e != nil {
		return Installation{}, e
	}
	defer resp.Body.Close()
	file, e := os.CreateTemp("", "castorice-download-*.zip")
	if e != nil {
		return Installation{}, e
	}
	defer os.Remove(file.Name())
	n, e := io.Copy(io.MultiWriter(file, &progressWriter{0, t.Size, progress}), io.LimitReader(resp.Body, t.Size+1))
	ce := file.Close()
	if e != nil {
		return Installation{}, e
	}
	if ce != nil {
		return Installation{}, ce
	}
	if n != t.Size {
		return Installation{}, ErrUntrusted
	}
	return s.Install(ctx, verified, edition, file.Name())
}
