package hub

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"time"
)

// Monitor performs metadata checks only. The host decides whether and when to
// activate a verified update. Never trigger installation from model output.
func (s Store) Monitor(ctx context.Context, base string, every time.Duration, report func(*Release, bool, error)) error {
	if every < time.Minute || report == nil {
		return ErrProtocol
	}
	for {
		r, e := fetchRelease(ctx, base, s.Preview)
		if ctx.Err() != nil {
			return ctx.Err()
		}
		available := false
		if e == nil {
			available, e = s.Check(r)
		}
		if e != nil {
			r = nil
		}
		report(r, available, e)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(every):
		}
	}
}

// Uninstall removes only verified SDK-managed program directories. The caller
// must obtain explicit consent for a shared uninstall, separate from disabling Studio.
func (s Store) Uninstall(ctx context.Context) error {
	unlock, e := s.lock()
	if e != nil {
		return e
	}
	defer unlock()
	state, e := s.state()
	if e != nil {
		return e
	}
	if state.Current == "" {
		return os.ErrNotExist
	}
	entries, e := os.ReadDir(s.Dir)
	if e != nil {
		return e
	}
	var versions []string
	var current Installation
	for _, item := range entries {
		if !id32.MatchString(item.Name()) || !item.IsDir() {
			continue
		}
		dir := filepath.Join(s.Dir, item.Name())
		if _, err := os.Lstat(filepath.Join(dir, "index.json.sig")); errors.Is(err, os.ErrNotExist) {
			continue
		}
		contents, err := os.ReadDir(dir)
		if err != nil {
			return err
		}
		if len(contents) != 3 {
			return ErrUntrusted
		}
		app, err := s.verify(item.Name())
		if err != nil {
			return err
		}
		versions = append(versions, item.Name())
		if item.Name() == state.Current {
			current = app
		}
	}
	if current.Directory == "" {
		return ErrUntrusted
	}
	if _, e = run(ctx, current, "stop-if-idle"); e != nil {
		return e
	}
	root, e := os.OpenRoot(s.Dir)
	if e != nil {
		return e
	}
	defer root.Close()
	if e = root.Remove("active.json"); e != nil {
		return e
	}
	for _, id := range versions {
		if e = root.RemoveAll(id); e != nil {
			return e
		}
	}
	return nil
}
