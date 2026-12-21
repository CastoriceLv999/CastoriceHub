package hub

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestChatReview(t *testing.T) {
	cap := Capabilities{Configured: true, RouteID: digest(nil)}
	cap.Dispatch.Version, cap.Dispatch.NativeReview = 1, 1
	turn, err := cap.PlanCommon("space", "session", "打开演示应用")
	if err != nil {
		t.Fatal(err)
	}
	if cap.EnableChatReview(&turn, 55) == nil || turn.OwnerWindow != 0 {
		t.Fatal("legacy opt-in")
	}
	b, _ := json.Marshal(turn)
	if strings.Contains(string(b), "review_surface") {
		t.Fatal(string(b))
	}
	cap.Dispatch.ChatReview = 1
	if cap.EnableChatReview(&turn, 0) == nil || cap.EnableChatReview(&turn, 55) != nil {
		t.Fatal("owner binding")
	}
	ref := strings.Repeat("b", 32)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if r.Method != "POST" || json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("request")
		}
		if r.URL.Path == "/api/v1/host/turns" {
			if body["review_surface"] != "chat" || body["owner_window"] != float64(55) {
				t.Error(body)
			}
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, `data: {"type":"message.start"}

data: {"type":"step.progress","step_id":"step","review_at":"hub","review_surface":"chat","review_height_dip":136,"review_ref":"%s"}

data: {"type":"message.end","status":"completed"}

`, ref)
			return
		}
		if r.URL.Path != "/api/v1/host/turns/"+turn.ID+"/reviews/"+ref+"/layout" || len(body) != 3 || body["step_id"] != "step" || body["visible"] != false {
			t.Error(r.URL.Path, body)
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"seq":1,"state":"hidden","height_dip":136,"heartbeat_ms":250}`)
	}))
	defer server.Close()
	client := public(server.URL + "/api/v1/host")
	defer client.Close()
	ctx := context.Background()
	var e Event
	if err := client.Start(ctx, turn, func(x Event) error {
		if x.ReviewSurface != "" {
			e = x
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if e.ReviewHeightDIP != 136 || client.Decide(ctx, turn.ID, e, true, "") == nil {
		t.Fatal(e)
	}
	r, err := client.PlaceReview(ctx, turn, e, ReviewLayout{Seq: 1})
	if err != nil || r.HeartbeatMS != 250 {
		t.Fatal(r, err)
	}
	e.ReviewRef = "../bad"
	if _, err := client.PlaceReview(ctx, turn, e, ReviewLayout{Seq: 2}); err == nil {
		t.Fatal("unsafe ref")
	}
}
