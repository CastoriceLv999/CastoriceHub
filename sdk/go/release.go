package hub

import (
	"archive/zip"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	_ "embed"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

//go:embed release.pub
var pinned string
var ErrUntrusted = errors.New("untrusted or incompatible hub release")
var ErrBusy = errors.New("shared hub in use")

const versionCore = "(?:0|[1-9][0-9]{0,5})(?:[.](?:0|[1-9][0-9]{0,5})){2}"

var versionPattern = regexp.MustCompile("^" + versionCore + "$")
var previewPattern = regexp.MustCompile("^" + versionCore + "-preview[.][1-9][0-9]{0,5}$")

func versionAllowed(version string, preview bool) bool {
	if preview {
		return previewPattern.MatchString(version)
	}
	return versionPattern.MatchString(version)
}

const maxArchive = 256 << 20
const maxExpanded = 512 << 20
const maxIndex = 64 << 10

type Target struct {
	Name, Edition, SHA256 string
	Size                  int64  `json:"bytes"`
	Expanded              int64  `json:"expanded_bytes"`
	Manifest              string `json:"manifest_sha256"`
}
type index struct {
	Schema                              int
	Service, Version, Platform, Channel string
	Min                                 int    `json:"protocol_min"`
	Max                                 int    `json:"protocol_max"`
	KeyID                               string `json:"key_id"`
	Published, Expires                  int64
	Targets                             []Target
}
type Release struct {
	meta     index
	raw, sig []byte
}

func (r *Release) Version() string { return r.meta.Version }
func (r *Release) Target(edition string) (Target, error) {
	for _, t := range r.meta.Targets {
		if t.Edition == edition {
			return t, nil
		}
	}
	return Target{}, ErrUntrusted
}
func digest(b []byte) string          { h := sha256.Sum256(b); return hex.EncodeToString(h[:]) }
func signatureKey() ed25519.PublicKey { v, _ := hex.DecodeString(strings.TrimSpace(pinned)); return v }
func verify(raw, sig []byte, pub ed25519.PublicKey, now int64, preview bool) (*Release, error) {
	channel := "stable"
	if preview {
		channel = "preview"
	}
	if len(raw) > maxIndex || len(sig) > 256 || len(pub) != ed25519.PublicKeySize {
		return nil, ErrUntrusted
	}
	sign, e := base64.StdEncoding.DecodeString(strings.TrimSpace(string(sig)))
	if e != nil || !ed25519.Verify(pub, append([]byte("CastoriceHub.release.v1\x00"), raw...), sign) {
		return nil, ErrUntrusted
	}
	var m index
	if json.Unmarshal(raw, &m) != nil || m.Schema != 1 || m.Service != "castorice-agent" || m.Platform != "windows-x64" || m.Channel != channel || m.KeyID != digest(pub) || !versionAllowed(m.Version, preview) || m.Min != 1 || m.Max < 1 || len(m.Targets) != 2 {
		return nil, ErrUntrusted
	}
	if now > 0 && (m.Published > now+300 || m.Expires <= now || m.Expires <= m.Published || m.Expires-m.Published > 90*86400) {
		return nil, ErrUntrusted
	}
	seen := map[string]bool{}
	for _, t := range m.Targets {
		label := map[string]string{"lite": "Lite", "full": "Full"}[t.Edition]
		if label == "" || seen[t.Edition] || t.Name != "CastoriceHub-"+m.Version+"-"+label+"-win-x64.zip" || t.Size <= 0 || t.Size > maxArchive || t.Expanded <= 0 || t.Expanded > maxExpanded || !digestID.MatchString(t.SHA256) || !digestID.MatchString(t.Manifest) {
			return nil, ErrUntrusted
		}
		seen[t.Edition] = true
	}
	return &Release{m, append([]byte(nil), raw...), append([]byte(nil), sig...)}, nil
}

// VerifyRelease accepts stable releases signed by the embedded publisher only.
func VerifyRelease(raw, sig []byte) (*Release, error) {
	return verify(raw, sig, signatureKey(), time.Now().Unix(), false)
}

// VerifyPreviewRelease requires both a signed preview channel and an x.y.z-preview.N version.
func VerifyPreviewRelease(raw, sig []byte) (*Release, error) {
	return verify(raw, sig, signatureKey(), time.Now().Unix(), true)
}
func limited(r io.Reader, n int64) ([]byte, error) {
	b, e := io.ReadAll(io.LimitReader(r, n+1))
	if e != nil {
		return nil, e
	}
	if int64(len(b)) > n {
		return nil, ErrUntrusted
	}
	return b, nil
}
func read(path string, n int64) ([]byte, error) {
	f, e := os.Open(path)
	if e != nil {
		return nil, e
	}
	defer f.Close()
	return limited(f, n)
}
func releaseFiles(dir string, now int64, preview bool) (*Release, error) {
	b, e := read(filepath.Join(dir, "index.json"), maxIndex)
	if e != nil {
		return nil, e
	}
	sig, e := read(filepath.Join(dir, "index.json.sig"), 256)
	if e != nil {
		return nil, e
	}
	return verify(b, sig, signatureKey(), now, preview)
}
func OpenRelease(dir string) (*Release, error) { return releaseFiles(dir, time.Now().Unix(), false) }

// OpenPreviewRelease verifies a local preview index using the pinned publisher.
func OpenPreviewRelease(dir string) (*Release, error) {
	return releaseFiles(dir, time.Now().Unix(), true)
}
func fetch(ctx context.Context, base, name string) (*http.Response, error) {
	u, e := url.Parse(base)
	if e != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return nil, ErrUntrusted
	}
	client := &http.Client{Timeout: 10 * time.Minute, Transport: &http.Transport{Proxy: nil, DisableCompression: true, DisableKeepAlives: true}, CheckRedirect: func(req *http.Request, via []*http.Request) error {
		if len(via) > 4 || req.URL.Scheme != "https" || req.URL.User != nil {
			return ErrUntrusted
		}
		if req.URL.Host != u.Host && !(u.Host == "github.com" && req.URL.Host == "release-assets.githubusercontent.com") {
			return ErrUntrusted
		}
		return nil
	}}
	req, e := http.NewRequestWithContext(ctx, "GET", strings.TrimRight(base, "/")+"/"+name, nil)
	if e != nil {
		return nil, e
	}
	res, e := client.Do(req)
	if e != nil {
		return nil, e
	}
	if res.StatusCode != 200 {
		res.Body.Close()
		return nil, &HTTPError{res.StatusCode, "release_download"}
	}
	return res, nil
}
func FetchRelease(ctx context.Context, base string) (*Release, error) {
	return fetchRelease(ctx, base, false)
}

// FetchPreviewRelease reads a preview index from the caller's trusted HTTPS base.
func FetchPreviewRelease(ctx context.Context, base string) (*Release, error) {
	return fetchRelease(ctx, base, true)
}

func fetchRelease(ctx context.Context, base string, preview bool) (*Release, error) {
	var data [][]byte
	for _, name := range []string{"index.json", "index.json.sig"} {
		res, e := fetch(ctx, base, name)
		if e != nil {
			return nil, e
		}
		raw, e := limited(res.Body, maxIndex)
		res.Body.Close()
		if e != nil {
			return nil, e
		}
		data = append(data, raw)
	}
	return verify(data[0], data[1], signatureKey(), time.Now().Unix(), preview)
}

type manifest struct {
	Service, Version, Edition, Platform, Entrypoint, Kind string
	Schema                                                int `json:"package_schema"`
	Min                                                   int `json:"protocol_min"`
	Max                                                   int `json:"protocol_max"`
	Lifecycle                                             int
	Files                                                 map[string]string
}

func safePath(p string) bool {
	if !fs.ValidPath(p) || p == "." || !filepath.IsLocal(p) || strings.ContainsAny(p, "\\:\x00") {
		return false
	}
	for _, part := range strings.Split(p, "/") {
		if strings.TrimRight(part, ". ") != part {
			return false
		}
	}
	return true
}
func inventory(raw []byte, t Target, version string) (manifest, error) {
	var m manifest
	if digest(raw) != t.Manifest || json.Unmarshal(raw, &m) != nil || m.Schema != 1 || m.Lifecycle != 1 || m.Min != 1 || m.Max < 1 || m.Service != "castorice-agent" || m.Kind != "standalone" || m.Version != version || m.Platform != "windows-x64" || m.Edition != t.Edition || m.Entrypoint != "CastoriceHub.exe" || len(m.Files) > 10000 || m.Files[m.Entrypoint] == "" || m.Files["web/index.html"] == "" {
		return m, ErrUntrusted
	}
	seen := map[string]bool{"hub.json": true}
	for name, sum := range m.Files {
		lower := strings.ToLower(name)
		if seen[lower] || !safePath(name) || !digestID.MatchString(sum) {
			return m, ErrUntrusted
		}
		seen[lower] = true
	}
	return m, nil
}
func checkArchive(f *os.File, t Target) error {
	if _, e := f.Seek(0, 0); e != nil {
		return e
	}
	hash := sha256.New()
	n, e := io.Copy(hash, io.LimitReader(f, t.Size+1))
	if e != nil || n != t.Size || hex.EncodeToString(hash.Sum(nil)) != t.SHA256 {
		return ErrUntrusted
	}
	return nil
}
func (r *Release) VerifyArchive(edition, path string) error {
	t, e := r.Target(edition)
	if e != nil {
		return e
	}
	f, e := os.Open(path)
	if e != nil {
		return e
	}
	defer f.Close()
	return checkArchive(f, t)
}

func extract(ctx context.Context, archive *os.File, t Target, version, output string) error {
	if e := checkArchive(archive, t); e != nil {
		return e
	}
	zr, e := zip.NewReader(archive, t.Size)
	if e != nil || len(zr.File) > 10001 {
		return ErrUntrusted
	}
	prefix := "CastoriceHub-" + map[string]string{"lite": "Lite", "full": "Full"}[t.Edition] + "/"
	entries := map[string]*zip.File{}
	total := int64(0)
	for _, f := range zr.File {
		name, ok := strings.CutPrefix(f.Name, prefix)
		if !ok || !safePath(name) || entries[name] != nil || !f.Mode().IsRegular() || f.UncompressedSize64 > maxExpanded {
			return ErrUntrusted
		}
		total += int64(f.UncompressedSize64)
		if total > t.Expanded {
			return ErrUntrusted
		}
		entries[name] = f
	}
	if total != t.Expanded || entries["hub.json"] == nil {
		return ErrUntrusted
	}
	meta, e := entries["hub.json"].Open()
	if e != nil {
		return e
	}
	raw, e := limited(meta, 2<<20)
	meta.Close()
	if e != nil {
		return e
	}
	m, e := inventory(raw, t, version)
	if e != nil || len(m.Files)+1 != len(entries) {
		return ErrUntrusted
	}
	if e = os.Mkdir(output, 0700); e != nil {
		return e
	}
	root, e := os.OpenRoot(output)
	if e != nil {
		return e
	}
	defer root.Close()
	m.Files["hub.json"] = t.Manifest
	for name, sum := range m.Files {
		if e = ctx.Err(); e != nil {
			return e
		}
		f := entries[name]
		if f == nil {
			return ErrUntrusted
		}
		rel := filepath.FromSlash(name)
		if e = root.MkdirAll(filepath.Dir(rel), 0700); e != nil {
			return e
		}
		src, e := f.Open()
		if e != nil {
			return e
		}
		dest, e := root.OpenFile(rel, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0700)
		if e != nil {
			src.Close()
			return e
		}
		hash := sha256.New()
		expected := int64(f.UncompressedSize64)
		n, copyErr := io.Copy(io.MultiWriter(dest, hash), io.LimitReader(src, expected+1))
		src.Close()
		closeErr := dest.Close()
		if copyErr != nil || closeErr != nil || n != expected || hex.EncodeToString(hash.Sum(nil)) != sum {
			return ErrUntrusted
		}
	}
	return nil
}
func compareVersion(a, b string) int {
	var x, y [4]int
	for k, s := range []string{a, b} {
		dst := &x
		if k == 1 {
			dst = &y
		}
		core, suffix, preview := strings.Cut(s, "-preview.")
		fmt.Sscanf(core, "%d.%d.%d", &dst[0], &dst[1], &dst[2])
		if preview {
			fmt.Sscanf(suffix, "%d", &dst[3])
		} else {
			dst[3] = 1_000_000 // A final release follows all six-digit preview numbers.
		}
	}
	for i := range x {
		if x[i] != y[i] {
			return x[i] - y[i]
		}
	}
	return 0
}
