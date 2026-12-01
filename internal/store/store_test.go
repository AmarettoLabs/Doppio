package store

import (
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/AmarettoLabs/Doppio/internal/model"
)

func TestWorkingAgents(t *testing.T) {
	s, err := Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.CreateTask("a1", "manual", "t", "in", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := s.CreateTask("a2", "manual", "t", "in", ""); err != nil {
		t.Fatal(err)
	}
	if w := s.WorkingAgents(); !w["a1"] || !w["a2"] {
		t.Fatalf("pending tasks: got %v", w)
	}
	claimed := s.ClaimNextTask("a1")
	if w := s.WorkingAgents(); !w["a1"] {
		t.Fatalf("after claim: got %v", w)
	}
	if err := s.FinishTask(claimed.ID, "done", "ok", ""); err != nil {
		t.Fatal(err)
	}
	if w := s.WorkingAgents(); w["a1"] || !w["a2"] {
		t.Fatalf("after finish: got %v", w)
	}
}

func TestTaskRetention(t *testing.T) {
	dir := t.TempDir()
	s, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	finish := func(agent, title string) {
		t.Helper()
		if _, err := s.CreateTask(agent, "manual", title, "in", ""); err != nil {
			t.Fatal(err)
		}
		c := s.ClaimNextTask(agent)
		if err := s.FinishTask(c.ID, "done", "", ""); err != nil {
			t.Fatal(err)
		}
	}
	titles := func(agent string) []string {
		var out []string
		for _, t := range s.TasksFor(agent) {
			out = append(out, t.Title+":"+t.Status)
		}
		return out
	}
	// No cap yet: everything is kept.
	for _, n := range []string{"f1", "f2", "f3", "f4"} {
		finish("a1", n)
		time.Sleep(time.Millisecond)
	}
	finish("a2", "other")
	if _, err := s.CreateTask("a1", "manual", "queued", "in", ""); err != nil {
		t.Fatal(err)
	}

	// Setting the cap prunes the oldest finished tasks; queued ones stay.
	if err := s.SetTaskRetention(2); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(titles("a1"), " "); got != "queued:pending f4:done f3:done" {
		t.Fatalf("after cap: %s", got)
	}
	if got := strings.Join(titles("a2"), " "); got != "other:done" {
		t.Fatalf("other agent: %s", got)
	}

	// A new finish prunes as it happens, and the pruning is saved.
	time.Sleep(time.Millisecond)
	c := s.ClaimNextTask("a1")
	if err := s.FinishTask(c.ID, "failed", "", "boom"); err != nil {
		t.Fatal(err)
	}
	s2, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	s = s2
	if got := strings.Join(titles("a1"), " "); got != "queued:failed f4:done" {
		t.Fatalf("after finish: %s", got)
	}
}

func TestTaskEventsFollowTaskRetention(t *testing.T) {
	s, err := Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	run := func(title string) string {
		t.Helper()
		task, err := s.CreateTask("a1", "manual", title, "in", "")
		if err != nil {
			t.Fatal(err)
		}
		s.ClaimNextTask("a1")
		s.AppendEvents("a1", task.ID, []model.Event{{Type: "log", Content: title}})
		if err := s.FinishTask(task.ID, "done", "", ""); err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Millisecond)
		return task.ID
	}
	contents := func() string {
		var out []string
		for _, e := range s.EventsSince("a1", 0) {
			out = append(out, e.Content)
		}
		return strings.Join(out, " ")
	}
	run("t1")
	s.AppendEvents("a1", "", []model.Event{{Type: "log", Content: "check"}})
	run("t2")
	run("t3")

	// Keeping two tasks drops the oldest task's events with it.
	if err := s.SetTaskRetention(2); err != nil {
		t.Fatal(err)
	}
	if got := contents(); got != "check t2 t3" {
		t.Fatalf("after cap: %q", got)
	}
	// A later finish prunes the next oldest task and its events.
	run("t4")
	if got := contents(); got != "check t3 t4" {
		t.Fatalf("after finish: %q", got)
	}

	// Loose events (no task) are capped on their own.
	for i := 0; i < keepLooseEvents+3; i++ {
		s.AppendEvents("a1", "", []model.Event{{Type: "log", Content: "poll"}})
	}
	loose := 0
	for _, e := range s.EventsSince("a1", 0) {
		if e.TaskID == "" {
			loose++
		}
	}
	if loose != keepLooseEvents {
		t.Fatalf("loose events: got %d, want %d", loose, keepLooseEvents)
	}
}

func TestTaskEvents(t *testing.T) {
	s, err := Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	// Three saved tasks (the last one running), each after a loose event,
	// then two queued ones.
	for i, title := range []string{"t1", "t2", "t3"} {
		s.AppendEvents("a1", "", []model.Event{{Type: "log", Content: "before " + title}})
		time.Sleep(time.Millisecond)
		task, err := s.CreateTask("a1", "manual", title, "in", "")
		if err != nil {
			t.Fatal(err)
		}
		s.ClaimNextTask("a1")
		s.AppendEvents("a1", task.ID, []model.Event{{Type: "log", Content: title}})
		if i < 2 {
			if err := s.FinishTask(task.ID, "done", "", ""); err != nil {
				t.Fatal(err)
			}
		}
		time.Sleep(time.Millisecond)
	}
	for _, title := range []string{"q1", "q2"} {
		task, err := s.CreateTask("a1", "manual", title, "in", "")
		if err != nil {
			t.Fatal(err)
		}
		s.AppendEvents("a1", task.ID, []model.Event{{Type: "status", Content: "queued " + title}})
		time.Sleep(time.Millisecond)
	}
	s.AppendEvents("a2", "", []model.Event{{Type: "log", Content: "other agent"}})
	contents := func(n int) string {
		var out []string
		for _, e := range s.TaskEvents("a1", n) {
			out = append(out, e.Content)
		}
		return strings.Join(out, " ")
	}
	// Queued tasks don't count: the running task stays in a window of one,
	// even though two queued tasks are newer.
	if got := contents(1); got != "t3 queued q1 queued q2" {
		t.Fatalf("1 saved task: %q", got)
	}
	// Two saved tasks, the queued ones, and loose events since t2.
	if got := contents(2); got != "t2 before t3 t3 queued q1 queued q2" {
		t.Fatalf("2 saved tasks: %q", got)
	}
	// Asking for every saved task returns everything.
	want := "before t1 t1 before t2 t2 before t3 t3 queued q1 queued q2"
	if got := contents(3); got != want {
		t.Fatalf("3 saved tasks: %q", got)
	}
	if got := contents(0); got != want {
		t.Fatalf("all: %q", got)
	}
}

func TestTaskEventsAreCappedPerTask(t *testing.T) {
	s, err := Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	task, err := s.CreateTask("a1", "manual", "big", "in", "")
	if err != nil {
		t.Fatal(err)
	}
	other, err := s.CreateTask("a1", "manual", "small", "in", "")
	if err != nil {
		t.Fatal(err)
	}
	s.AppendEvents("a1", other.ID, []model.Event{{Type: "log", Content: "keep me"}})
	batch := make([]model.Event, 0, 500)
	for i := 0; i < keepTaskEvents+700; i++ {
		batch = append(batch, model.Event{Type: "log", Content: fmt.Sprint(i)})
		if len(batch) == cap(batch) {
			s.AppendEvents("a1", task.ID, batch)
			batch = batch[:0]
		}
	}
	s.AppendEvents("a1", task.ID, batch)
	var mine []model.Event
	kept := false
	for _, e := range s.EventsSince("a1", 0) {
		switch e.TaskID {
		case task.ID:
			mine = append(mine, e)
		case other.ID:
			kept = true
		}
	}
	if len(mine) != keepTaskEvents || mine[0].Content != fmt.Sprint(700) || !kept {
		t.Fatalf("got %d events from %q, other task kept: %v", len(mine), mine[0].Content, kept)
	}
}

func TestLateEventsForPrunedTasksAreDropped(t *testing.T) {
	s, err := Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err := s.SetTaskRetention(1); err != nil {
		t.Fatal(err)
	}
	var ids []string
	for _, title := range []string{"a", "b"} {
		task, err := s.CreateTask("a1", "manual", title, "in", "")
		if err != nil {
			t.Fatal(err)
		}
		s.ClaimNextTask("a1")
		if err := s.FinishTask(task.ID, "done", "", ""); err != nil {
			t.Fatal(err)
		}
		ids = append(ids, task.ID)
		time.Sleep(time.Millisecond)
	}
	// Task a was pruned when b finished; another agent's task isn't a1's.
	other, err := s.CreateTask("a2", "manual", "x", "in", "")
	if err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{ids[0], other.ID, "missing"} {
		if got := s.AppendEvents("a1", id, []model.Event{{Type: "log", Content: "late"}}); len(got) != 0 {
			t.Fatalf("event for %s was kept", id)
		}
	}
	if got := s.AppendEvents("a1", ids[1], []model.Event{{Type: "log", Content: "kept"}}); len(got) != 1 {
		t.Fatal("event for a live task was dropped")
	}
	for _, e := range s.EventsSince("a1", 0) {
		if e.Content == "late" {
			t.Fatalf("late event stored: %+v", e)
		}
	}
}

func TestTaskRetentionSavesTasksWithoutEvents(t *testing.T) {
	dir := t.TempDir()
	s, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, title := range []string{"t1", "t2"} {
		if _, err := s.CreateTask("a1", "manual", title, "in", ""); err != nil {
			t.Fatal(err)
		}
		c := s.ClaimNextTask("a1")
		if err := s.FinishTask(c.ID, "done", "", ""); err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Millisecond)
	}
	if err := s.SetTaskRetention(1); err != nil {
		t.Fatal(err)
	}
	reopened, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	if got := reopened.TasksFor("a1"); len(got) != 1 || got[0].Title != "t2" {
		t.Fatalf("after reopen: %d tasks", len(got))
	}
}

func TestTaskRetentionIsClampedToMax(t *testing.T) {
	s, err := Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for _, keep := range []int{0, -3, MaxTaskRetention + 10} {
		if err := s.SetTaskRetention(keep); err != nil {
			t.Fatal(err)
		}
		if s.keepTasks < 1 || s.keepTasks > MaxTaskRetention {
			t.Fatalf("keep %d: got %d", keep, s.keepTasks)
		}
	}
}

func TestTaskRetentionTrimsOversizedLogs(t *testing.T) {
	dir := t.TempDir()
	s, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	task, err := s.CreateTask("a1", "manual", "old", "in", "")
	if err != nil {
		t.Fatal(err)
	}
	// A log stored before the per-task cap existed.
	for i := 0; i < keepTaskEvents+5; i++ {
		s.data.Events = append(s.data.Events, model.Event{ID: int64(i + 1), AgentID: "a1", TaskID: task.ID, Content: fmt.Sprint(i)})
	}
	s.data.Events = append(s.data.Events, model.Event{ID: int64(keepTaskEvents + 6), AgentID: "a1", Content: "loose"})
	if err := s.SetTaskRetention(5); err != nil {
		t.Fatal(err)
	}
	reopened, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	evs := reopened.EventsSince("a1", 0)
	if len(evs) != keepTaskEvents+1 || evs[0].Content != "5" || evs[len(evs)-1].Content != "loose" {
		t.Fatalf("got %d events, first %q", len(evs), evs[0].Content)
	}
}
