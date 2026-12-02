package api

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/AmarettoLabs/Doppio/internal/model"
)

func agentJSON(extra string) string {
	base := `{"name":"a","persona":"p","task":"t","provider":"openai","model":"m",` +
		`"gitProvider":"github","gitToken":"tok","gitLogin":"bot","gitRepos":["o/r"]`
	if extra != "" {
		base += "," + extra
	}
	return base + "}"
}

func TestCreateAgentRequiresOwnerWithGit(t *testing.T) {
	srv, _ := newTestServer(t, "")
	rec := do(srv.Handler(), "POST", "/api/agents", "", agentJSON(""))
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "ownerLogin") {
		t.Fatalf("no owner: got %d %s", rec.Code, rec.Body)
	}
	// Without a git account no owner is needed.
	rec = do(srv.Handler(), "POST", "/api/agents", "",
		`{"name":"a","persona":"p","task":"t","provider":"openai","model":"m"}`)
	if rec.Code != http.StatusCreated {
		t.Fatalf("no git: got %d %s", rec.Code, rec.Body)
	}
}

func TestGiteaNeedsABaseURL(t *testing.T) {
	srv, _ := newTestServer(t, "")
	h := srv.Handler()

	gitea := func(extra string) string {
		return `{"name":"a","persona":"p","task":"t","provider":"openai","model":"m",` +
			`"gitProvider":"gitea","gitToken":"tok","gitLogin":"bot","gitRepos":["o/r"],"ownerLogin":"me"` +
			extra + "}"
	}
	// No base URL, or not an http(s) URL: refused.
	for _, extra := range []string{"", `,"gitBaseURL":""`, `,"gitBaseURL":"gitea.example.com"`, `,"gitBaseURL":"ftp://gitea.example.com"`} {
		rec := do(h, "POST", "/api/agents", "", gitea(extra))
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "gitBaseURL") {
			t.Errorf("extra %q: got %d %s", extra, rec.Code, rec.Body)
		}
	}
	// An http(s) URL is accepted and stored.
	rec := do(h, "POST", "/api/agents", "", gitea(`,"gitBaseURL":"https://gitea.example.com"`))
	if rec.Code != http.StatusCreated {
		t.Fatalf("gitea with base URL: got %d %s", rec.Code, rec.Body)
	}
	var v AgentView
	if err := json.Unmarshal(rec.Body.Bytes(), &v); err != nil {
		t.Fatal(err)
	}
	if v.GitProvider != "gitea" || v.GitBaseURL != "https://gitea.example.com" {
		t.Fatalf("stored: provider %q base %q", v.GitProvider, v.GitBaseURL)
	}
	// Unknown providers are still refused.
	rec = do(h, "POST", "/api/agents", "", `{"name":"a","persona":"p","task":"t","provider":"openai","model":"m","gitProvider":"bitbucket"}`)
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "gitProvider") {
		t.Fatalf("unknown provider: got %d %s", rec.Code, rec.Body)
	}
	// The catalog lists Gitea.
	rec = do(h, "GET", "/api/providers", "", "")
	if !strings.Contains(rec.Body.String(), `{"id":"gitea","name":"Gitea"}`) {
		t.Fatalf("git providers: %s", rec.Body)
	}
}

func TestAgentTriggers(t *testing.T) {
	srv, _ := newTestServer(t, "")
	h := srv.Handler()

	for _, bad := range []string{`"triggers":[]`, `"triggers":["deploys"]`} {
		rec := do(h, "POST", "/api/agents", "", agentJSON(`"ownerLogin":"me",`+bad))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: got %d %s", bad, rec.Code, rec.Body)
		}
	}

	// Unset triggers mean all of them.
	rec := do(h, "POST", "/api/agents", "", agentJSON(`"ownerLogin":"@me"`))
	if rec.Code != http.StatusCreated {
		t.Fatalf("create: got %d %s", rec.Code, rec.Body)
	}
	var v AgentView
	if err := json.Unmarshal(rec.Body.Bytes(), &v); err != nil {
		t.Fatal(err)
	}
	all := []string{"review_requests", "mentions", "assigned_issues", "assigned_prs"}
	if !reflect.DeepEqual(v.Triggers, all) || v.OwnerLogin != "me" {
		t.Fatalf("defaults: triggers %v owner %q", v.Triggers, v.OwnerLogin)
	}

	// Update with triggers sets them (deduped); without keeps them.
	rec = do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me","triggers":["review_requests","review_requests"]`))
	if rec.Code != http.StatusOK {
		t.Fatalf("update: got %d %s", rec.Code, rec.Body)
	}
	rec = do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me"`))
	_ = json.Unmarshal(rec.Body.Bytes(), &v)
	if !reflect.DeepEqual(v.Triggers, []string{"review_requests"}) {
		t.Fatalf("after updates: %v", v.Triggers)
	}
}

func TestAgentEngine(t *testing.T) {
	srv, _ := newTestServer(t, "")
	h := srv.Handler()

	rec := do(h, "POST", "/api/agents", "", agentJSON(`"ownerLogin":"me"`))
	var v AgentView
	if err := json.Unmarshal(rec.Body.Bytes(), &v); err != nil || rec.Code != http.StatusCreated {
		t.Fatalf("create: %d %s", rec.Code, rec.Body)
	}
	if v.Engine != "doppio" || v.TaskMinutes != 30 {
		t.Fatalf("defaults: engine %q, taskMinutes %d", v.Engine, v.TaskMinutes)
	}

	for body, want := range map[string]string{
		`"engine":"gemini"`:      "unknown engine",
		`"engine":"claude-code"`: "not available yet",
		`"taskMinutes":-1`:       "taskMinutes",
		`"taskMinutes":100000`:   "taskMinutes",
	} {
		rec := do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me",`+body))
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), want) {
			t.Errorf("%s: got %d %s", body, rec.Code, rec.Body)
		}
	}

	// A set limit sticks; omitting engine/limit keeps the stored values.
	do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me","engine":"doppio","taskMinutes":90`))
	rec = do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me"`))
	_ = json.Unmarshal(rec.Body.Bytes(), &v)
	if v.Engine != "doppio" || v.TaskMinutes != 90 {
		t.Fatalf("after updates: engine %q, taskMinutes %d", v.Engine, v.TaskMinutes)
	}

	rec = do(h, "GET", "/api/providers", "", "")
	if !strings.Contains(rec.Body.String(), `"engines":[{"id":"doppio","label":"Doppio loop","available":true},{"id":"vibe","label":"Mistral Vibe","available":true,"models":["mistral-large-4-0-3",`) {
		t.Fatalf("providers: %s", rec.Body)
	}
	if !strings.Contains(rec.Body.String(), `{"id":"qwen-code","label":"Qwen Code","available":true}`) {
		t.Fatalf("qwen-code engine not available: %s", rec.Body)
	}

	// Mistral Vibe is selectable, and sticks across updates.
	do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me","engine":"vibe"`))
	rec = do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me"`))
	_ = json.Unmarshal(rec.Body.Bytes(), &v)
	if v.Engine != "vibe" {
		t.Fatalf("engine after update: %q", v.Engine)
	}

	// Qwen Code is selectable too.
	do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me","engine":"qwen-code"`))
	rec = do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me"`))
	_ = json.Unmarshal(rec.Body.Bytes(), &v)
	if v.Engine != "qwen-code" {
		t.Fatalf("engine after update: %q", v.Engine)
	}
}

func TestToolCallMode(t *testing.T) {
	srv, _ := newTestServer(t, "")
	h := srv.Handler()
	create := func(extra string) AgentView {
		t.Helper()
		rec := do(h, "POST", "/api/agents", "", agentJSON("\"ownerLogin\":\"me\""+extra))
		var v AgentView
		if rec.Code != http.StatusCreated || json.Unmarshal(rec.Body.Bytes(), &v) != nil {
			t.Fatalf("create %s: %d %s", extra, rec.Code, rec.Body)
		}
		return v
	}
	// default: detect automatically
	if v := create(""); v.ToolCallMode != "" {
		t.Fatalf("default mode: %q", v.ToolCallMode)
	}
	for _, m := range []string{"native", "text"} {
		if v := create(",\"toolCallMode\":\"" + m + "\""); v.ToolCallMode != m {
			t.Fatalf("%s: got %q", m, v.ToolCallMode)
		}
	}
	// unknown modes are rejected
	for _, bad := range []string{"auto", "builtin"} {
		rec := do(h, "POST", "/api/agents", "", agentJSON(",\"toolCallMode\":\""+bad+"\""))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: got %d", bad, rec.Code)
		}
	}
	// the form sends the whole payload: an empty mode resets to detect
	v := create(",\"toolCallMode\":\"text\"")
	rec := do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON("\"ownerLogin\":\"me\",\"toolCallMode\":\"\""))
	_ = json.Unmarshal(rec.Body.Bytes(), &v)
	if v.ToolCallMode != "" {
		t.Fatalf("update reset: %q", v.ToolCallMode)
	}
	// and a set mode is kept when the payload repeats it
	v = create(",\"toolCallMode\":\"native\"")
	rec = do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON("\"ownerLogin\":\"me\",\"toolCallMode\":\"native\""))
	_ = json.Unmarshal(rec.Body.Bytes(), &v)
	if v.ToolCallMode != "native" {
		t.Fatalf("update kept native: %q", v.ToolCallMode)
	}
}

func TestMaxReplyTokens(t *testing.T) {
	srv, _ := newTestServer(t, "")
	h := srv.Handler()
	create := func(extra string) AgentView {
		t.Helper()
		rec := do(h, "POST", "/api/agents", "", agentJSON(`"ownerLogin":"me"`+extra))
		var v AgentView
		if rec.Code != http.StatusCreated || json.Unmarshal(rec.Body.Bytes(), &v) != nil {
			t.Fatalf("create %s: %d %s", extra, rec.Code, rec.Body)
		}
		return v
	}
	for extra, want := range map[string]int{
		``: 32768, // openai, its own API
		`,"apiBase":"https://api.openai.com/v1/"`: 32768,
		`,"apiBase":"https://llm-server:8443/v1"`: 8192,
		`,"provider":"custom"`:                    8192,
	} {
		if v := create(extra); v.DefaultMaxReplyTokens != want || v.MaxReplyTokens != 0 {
			t.Errorf("%s: default %d (want %d), set %d", extra, v.DefaultMaxReplyTokens, want, v.MaxReplyTokens)
		}
	}
	v := create(`,"maxReplyTokens":16000`)
	if v.MaxReplyTokens != 16000 {
		t.Fatalf("set: %d", v.MaxReplyTokens)
	}
	for _, bad := range []string{`,"maxReplyTokens":-5`, `,"maxReplyTokens":100`} {
		if rec := do(h, "POST", "/api/agents", "", agentJSON(`"ownerLogin":"me"`+bad)); rec.Code != http.StatusBadRequest {
			t.Errorf("%s: got %d", bad, rec.Code)
		}
	}
	// 0 on update goes back to the default.
	rec := do(h, "PATCH", "/api/agents/"+v.ID, "", agentJSON(`"ownerLogin":"me","maxReplyTokens":0`))
	_ = json.Unmarshal(rec.Body.Bytes(), &v)
	if v.MaxReplyTokens != 0 {
		t.Fatalf("reset: %d", v.MaxReplyTokens)
	}
}

// List fields are [] rather than null when unset (an agent stored without
// them, e.g. by an older version): the portal reads .length and calls .join.
func TestAgentListFieldsAreNeverNull(t *testing.T) {
	srv, st := newTestServer(t, "")
	h := srv.Handler()
	addAgent(t, st, "bare")
	for _, path := range []string{"/api/agents/bare", "/api/agents"} {
		rec := do(h, "GET", path, "", "")
		body := rec.Body.String()
		for _, f := range []string{`"emails":[]`, `"gitRepos":[]`, `"peerLogins":[]`} {
			if rec.Code != http.StatusOK || !strings.Contains(body, f) {
				t.Errorf("GET %s: want %s in %d %s", path, f, rec.Code, body)
			}
		}
		if strings.Contains(body, "null") {
			t.Errorf("GET %s: null in %s", path, body)
		}
	}
}

func TestListTasksPages(t *testing.T) {
	srv, st := newTestServer(t, "")
	addAgent(t, st, "a1")
	for i := 0; i < 25; i++ {
		task, err := st.CreateTask("a1", "manual", fmt.Sprintf("t%d", i), "in", "")
		if err != nil {
			t.Fatal(err)
		}
		st.ClaimNextTask("a1")
		if err := st.FinishTask(task.ID, "done", "", ""); err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Millisecond) // distinct CreatedAt, so newest-first is stable
	}
	h := srv.Handler()
	get := func(q string) (taskPage, int) {
		rec := do(h, "GET", "/api/agents/a1/tasks"+q, "", "")
		var p taskPage
		if rec.Code == http.StatusOK {
			if err := json.Unmarshal(rec.Body.Bytes(), &p); err != nil {
				t.Fatal(err)
			}
		}
		return p, rec.Code
	}

	p, _ := get("")
	if p.Total != 25 || len(p.Tasks) != defaultTaskPage || p.Tasks[0].Title != "t24" {
		t.Fatalf("default page: total %d, %d tasks, first %q", p.Total, len(p.Tasks), p.Tasks[0].Title)
	}
	if p.Tasks[defaultTaskPage-1].Title != "t20" {
		t.Fatalf("default page ends at %q", p.Tasks[defaultTaskPage-1].Title)
	}
	p, _ = get("?limit=10&offset=20")
	if p.Total != 25 || len(p.Tasks) != 5 || p.Tasks[0].Title != "t4" || p.Tasks[4].Title != "t0" {
		t.Fatalf("last page: total %d, %d tasks", p.Total, len(p.Tasks))
	}
	p, _ = get("?offset=40")
	if p.Total != 25 || p.Tasks == nil || len(p.Tasks) != 0 {
		t.Fatalf("past the end: %+v", p)
	}
	// Queued tasks are always listed first and don't count.
	for _, title := range []string{"q1", "q2"} {
		if _, err := st.CreateTask("a1", "manual", title, "in", ""); err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Millisecond)
	}
	p, _ = get("")
	if p.Total != 25 || p.Queued != 2 || len(p.Tasks) != 2+defaultTaskPage ||
		p.Tasks[0].Title != "q2" || p.Tasks[1].Title != "q1" || p.Tasks[2].Title != "t24" {
		t.Fatalf("with queued: total %d, queued %d, %d tasks", p.Total, p.Queued, len(p.Tasks))
	}
	p, _ = get("?offset=40")
	if len(p.Tasks) != 2 || p.Tasks[0].Title != "q2" {
		t.Fatalf("queued past the end: %d tasks", len(p.Tasks))
	}
	for _, q := range []string{"?limit=0", "?limit=501", "?limit=x", "?offset=-1"} {
		if _, code := get(q); code != http.StatusBadRequest {
			t.Errorf("%s: got %d", q, code)
		}
	}
}

func TestEventsByTasks(t *testing.T) {
	srv, st := newTestServer(t, "")
	addAgent(t, st, "a1")
	for i := 0; i < 7; i++ {
		task, err := st.CreateTask("a1", "manual", fmt.Sprintf("t%d", i), "in", "")
		if err != nil {
			t.Fatal(err)
		}
		st.ClaimNextTask("a1")
		st.AppendEvents("a1", task.ID, []model.Event{{Type: "log", Content: task.Title}})
		if err := st.FinishTask(task.ID, "done", "", ""); err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Millisecond)
	}
	h := srv.Handler()
	get := func(q string) ([]model.Event, int) {
		rec := do(h, "GET", "/api/agents/a1/events"+q, "", "")
		var evs []model.Event
		_ = json.Unmarshal(rec.Body.Bytes(), &evs)
		return evs, rec.Code
	}
	if evs, code := get("?tasks=3"); code != 200 || len(evs) != 3 || evs[0].Content != "t4" || evs[2].Content != "t6" {
		t.Fatalf("tasks=3: %d %+v", code, evs)
	}
	if evs, code := get(""); code != 200 || len(evs) != 7 {
		t.Fatalf("no window: %d %d events", code, len(evs))
	}
	for _, q := range []string{"?tasks=0", "?tasks=x", fmt.Sprintf("?tasks=%d", maxTaskPage+1)} {
		if _, code := get(q); code != 400 {
			t.Fatalf("%s: got %d, want 400", q, code)
		}
	}
}

func TestStreamReplaysOnceAndPassesLiveEvents(t *testing.T) {
	srv, st := newTestServer(t, "")
	addAgent(t, st, "a1")
	task, err := st.CreateTask("a1", "manual", "t", "in", "")
	if err != nil {
		t.Fatal(err)
	}
	replayed := st.AppendEvents("a1", task.ID, []model.Event{{Type: "log", Content: "replayed"}})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "GET", ts.URL+"/api/agents/a1/stream", nil)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	lines := bufio.NewScanner(resp.Body)
	next := func() string {
		t.Helper()
		for lines.Scan() {
			if c, ok := strings.CutPrefix(lines.Text(), "data: "); ok {
				var ev model.Event
				if err := json.Unmarshal([]byte(c), &ev); err != nil {
					t.Fatal(err)
				}
				return ev.Content
			}
		}
		t.Fatalf("stream ended: %v", lines.Err())
		return ""
	}
	if got := next(); got != "replayed" {
		t.Fatalf("replay: %q", got)
	}
	// The replayed event again (as if published during the replay) is
	// skipped; a new stored event and one outside the replay window pass.
	srv.broker.publish("a1", replayed[0])
	for _, ev := range st.AppendEvents("a1", "", []model.Event{{Type: "status", Content: "container started"}}) {
		srv.broker.publish("a1", ev)
	}
	srv.broker.publish("a1", model.Event{AgentID: "a1", Type: "log", Content: "older"}) // ID 0: never stored
	if got := next(); got != "container started" {
		t.Fatalf("live: %q", got)
	}
	if got := next(); got != "older" {
		t.Fatalf("outside the replay: %q", got)
	}
}
