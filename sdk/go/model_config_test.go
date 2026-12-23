package hub

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestModelConfigurationClient(t *testing.T) {
	request := ModelChange{Revision: 5, Mode: "modelbest", APIKey: "fixture-write-only", OwnerWindow: 17}
	if strings.Contains(fmt.Sprintf("%v %#v", request, request), request.APIKey) {
		t.Fatal("key in debug text")
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/host/configuration" || r.Header.Get("Authorization") != "Bearer test" {
			t.Error("wrong request")
			w.WriteHeader(403)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if r.Method == "POST" {
			var q ModelChange
			if json.NewDecoder(r.Body).Decode(&q) != nil || q != request {
				t.Error("incorrect change")
			}
			fmt.Fprint(w, `{"version":1,"revision":6,"mode":"modelbest","modelbest_ready":true}`)
			return
		}
		fmt.Fprint(w, `{"version":1,"revision":5,"mode":"local"}`)
	}))
	defer srv.Close()
	c := &Client{root: srv.URL + "/api/v1/host", token: "test", http: srv.Client()}
	ctx := t.Context()
	got, e := c.ModelConfig(ctx)
	if e != nil || got.Revision != 5 {
		t.Fatal(e)
	}
	got, e = c.SetModelConfig(ctx, request)
	if e != nil || !got.ModelBestReady {
		t.Fatal(e)
	}
	watching, stop := context.WithCancel(ctx)
	defer stop()
	calls := 0
	e = c.WatchModelConfig(watching, time.Second, func(ModelConfig) { calls++; stop() })
	if e != context.Canceled || calls != 1 {
		t.Fatal("watch cancellation failed", e)
	}
}
