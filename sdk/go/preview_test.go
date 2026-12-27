package hub

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"os"
	"strings"
	"testing"
)

func TestPreviewReleaseRequiresExplicitChannel(t *testing.T) {
	pub, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	catalog := func(channel, version string) ([]byte, []byte) {
		m := index{Service: "castorice-agent", Schema: 1, Version: version, Min: 1, Max: 1,
			Platform: "windows-x64", Channel: channel, Published: 100, Expires: 500, KeyID: digest(pub)}
		for _, edition := range []string{"Lite", "Full"} {
			m.Targets = append(m.Targets, Target{Name: "CastoriceHub-" + version + "-" + edition + "-win-x64.zip",
				Edition: strings.ToLower(edition), SHA256: digest(nil), Manifest: digest(nil), Size: 32, Expanded: 64})
		}
		raw, err := json.Marshal(m)
		if err != nil {
			t.Fatal(err)
		}
		sig := ed25519.Sign(key, append([]byte("CastoriceHub.release.v1\x00"), raw...))
		return raw, []byte(base64.StdEncoding.EncodeToString(sig))
	}
	for _, tc := range []struct {
		channel, version string
		stable, preview  bool
	}{
		{"stable", "1.7.0", true, false},
		{"preview", "1.7.0-preview.18", false, true},
		{"preview", "1.7.0", false, false},
		{"stable", "1.7.0-preview.19", false, false},
		{"preview", "1.7.0-preview.0", false, false},
		{"preview", "1.7.0-preview.01", false, false},
		{"preview", "1.7.0-preview.1000000", false, false},
		{"preview", "01.7.0-preview.19", false, false},
		{"preview", "1.7.0-rc.1", false, false},
		{"other", "1.7.0-preview.19", false, false},
	} {
		raw, sig := catalog(tc.channel, tc.version)
		_, stableErr := verify(raw, sig, pub, 150, false)
		_, previewErr := verify(raw, sig, pub, 150, true)
		if (stableErr == nil) != tc.stable || (previewErr == nil) != tc.preview {
			t.Error(tc, stableErr, previewErr)
		}
	}
	raw, sig := catalog("preview", "1.7.0-preview.19")
	if _, err := verify(raw, sig, pub, 500, true); err == nil {
		t.Error("accepted expired preview")
	}
	if _, err := VerifyPreviewRelease(raw, sig); err == nil {
		t.Error("accepted unpinned signer")
	}
	raw[9] ^= 1
	if _, err := verify(raw, sig, pub, 150, true); err == nil {
		t.Error("accepted changed preview")
	}
}

func TestPreviewStoreWatermark(t *testing.T) {
	if compareVersion("1.7.0-preview.19", "1.7.0-preview.9") <= 0 ||
		compareVersion("1.7.0-preview.18", "1.7.0-preview.19") >= 0 ||
		compareVersion("1.7.0", "1.7.0-preview.999999") <= 0 {
		t.Fatal("preview ordering")
	}
	stable := Store{Dir: t.TempDir()}
	preview := Store{Dir: stable.Dir, Preview: true}
	for _, version := range []string{"1.7.0-preview.19", "1.7.0"} {
		body, _ := json.Marshal(selection{Current: NewID(), Highest: version, Index: digest(nil)})
		if err := os.WriteFile(stable.pointer(), body, 0600); err != nil {
			t.Fatal(err)
		}
		_, errStable := stable.state()
		_, errPreview := preview.state()
		if (errStable == nil) != (version == "1.7.0") || (errPreview == nil) != (version != "1.7.0") {
			t.Fatal(version, errStable, errPreview)
		}
	}
}
