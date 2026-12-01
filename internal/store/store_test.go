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
	var ids []string
	for _, title := range []string{"t1", "t2", "t3"} {
		s.AppendEvents("a1", "", []model.Event{{Type: "log", Content: "before " + title}})
		time.Sleep(time.Millisecond)
		task, err := s.CreateTask("a1", "manual", title, "in", "")
		if err != nil {
			t.Fatal(err)
		}
		ids = append(ids, task.ID)
		time.Sleep(time.Millisecond)
	}
	for i, id := range ids {
		s.AppendEvents("a1", id, []model.Event{{Type: "log", Content: fmt.Sprintf("t%d", i+1)}})
	}
	s.AppendEvents("a1", "", []model.Event{{Type: "log", Content: "after"}})
	s.AppendEvents("a2", "", []model.Event{{Type: "log", Content: "other agent"}})
	contents := func(offset, n int) string {
		var out []string
		for _, e := range s.TaskEvents("a1", offset, n) {
			out = append(out, e.Content)
		}
		return strings.Join(out, " ")
	}
	// The newest two tasks, plus loose events since the older of them.
	if got := contents(0, 2); got != "before t3 t2 t3 after" {
		t.Fatalf("first page: %q", got)
	}
	// The next page: the oldest task plus the loose events before t2.
	if got := contents(2, 2); got != "before t1 before t2 t1" {
		t.Fatalf("second page: %q", got)
	}
	if got := contents(3, 2); got != "" {
		t.Fatalf("past the end: %q", got)
	}
	// Asking for every task returns everything.
	want := "before t1 before t2 before t3 t1 t2 t3 after"
	if got := contents(0, 3); got != want {
		t.Fatalf("3 tasks: %q", got)
	}
	if got := contents(0, 0); got != want {
		t.Fatalf("all: %q", got)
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
