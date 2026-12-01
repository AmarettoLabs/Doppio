// Package store persists agents, tasks and events to a JSON file in the data
// directory. The file holds secrets, so it is written with mode 0600.
package store

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"

	"github.com/AmarettoLabs/Doppio/internal/model"
)

// Data is the persisted state.
type Data struct {
	Skills      map[string]*model.Skill `json:"skills,omitempty"`
	Agents      map[string]*model.Agent `json:"agents"`
	Tasks       map[string]*model.Task  `json:"tasks"`
	Events      []model.Event           `json:"events"`
	NextEventID int64                   `json:"nextEventID"`
	// Accounts are the shared logins; their secrets live in files under
	// <dir>/accounts/<id>/, only the SecretSet flags are persisted here.
	Accounts map[string]*model.Account `json:"accounts,omitempty"`
}

// Store is a goroutine-safe JSON-file store.
type Store struct {
	mu        sync.Mutex
	dir       string
	path      string
	data      Data
	keepTasks int // max finished tasks kept per agent (1..MaxTaskRetention; 0 until SetTaskRetention)
}

// MaxTaskRetention is the most finished tasks an agent keeps: Doppio is a
// development tool, and older history isn't worth the disk (git has it).
const MaxTaskRetention = 50

// keepLooseEvents caps the events not tied to a task (git checks, container
// restarts) kept per agent. A task's own events live as long as the task.
const keepLooseEvents = 500

// keepTaskEvents caps the events kept per task: a runaway task (huge build
// output) keeps its newest lines instead of growing the store without limit.
const keepTaskEvents = 1000

// Dir is the directory the store was opened in (secrets live under it).
func (s *Store) Dir() string { return s.dir }

// SetTaskRetention caps how many finished (done/failed) tasks are kept per
// agent (1..MaxTaskRetention; the server refuses other values, and the store
// clamps them into that range) and prunes the oldest right away, together
// with their events; it also trims every task's log to keepTaskEvents.
// Pending and running tasks are never pruned. Later finishes prune as they
// happen.
func (s *Store) SetTaskRetention(keep int) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.keepTasks = min(max(keep, 1), MaxTaskRetention)
	agents := map[string]bool{}
	for _, t := range s.data.Tasks {
		agents[t.AgentID] = true
	}
	for _, e := range s.data.Events {
		agents[e.AgentID] = true
	}
	pruned := false
	for id := range agents {
		tasks := s.pruneTasksLocked(id)
		events := s.pruneEventsLocked(id)
		pruned = pruned || tasks || events
	}
	// Logs stored before the per-task cap existed (or under a higher one).
	if s.trimTaskEventsLocked() {
		pruned = true
	}
	if !pruned {
		return nil
	}
	return s.saveLocked()
}

// pruneEventsLocked drops an agent's events whose task no longer exists and
// all but the newest keepLooseEvents of those not tied to a task, reporting
// whether it dropped any.
func (s *Store) pruneEventsLocked(agentID string) bool {
	loose := 0
	for _, e := range s.data.Events {
		if e.AgentID == agentID && e.TaskID == "" {
			loose++
		}
	}
	dropLoose := max(0, loose-keepLooseEvents)
	kept := make([]model.Event, 0, len(s.data.Events))
	for _, e := range s.data.Events {
		if e.AgentID == agentID {
			if e.TaskID == "" && dropLoose > 0 {
				dropLoose--
				continue
			}
			if e.TaskID != "" && s.data.Tasks[e.TaskID] == nil {
				continue
			}
		}
		kept = append(kept, e)
	}
	if len(kept) == len(s.data.Events) {
		return false
	}
	s.data.Events = kept
	return true
}

// pruneTasksLocked drops an agent's oldest finished tasks beyond keepTasks,
// reporting whether it dropped any.
func (s *Store) pruneTasksLocked(agentID string) bool {
	if s.keepTasks <= 0 { // SetTaskRetention not called: keep everything
		return false
	}
	var finished []*model.Task
	for _, t := range s.data.Tasks {
		if t.AgentID == agentID && t.Status != "pending" && t.Status != "running" {
			finished = append(finished, t)
		}
	}
	if len(finished) <= s.keepTasks {
		return false
	}
	// Newest first by finish time (creation time if it never recorded one).
	at := func(t *model.Task) time.Time {
		if t.FinishedAt != nil {
			return *t.FinishedAt
		}
		return t.CreatedAt
	}
	sort.Slice(finished, func(i, j int) bool { return at(finished[i]).After(at(finished[j])) })
	for _, t := range finished[s.keepTasks:] {
		delete(s.data.Tasks, t.ID)
	}
	return true
}

// Open loads (or creates) the store in dir.
func Open(dir string) (*Store, error) {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	s := &Store{
		dir:  dir,
		path: filepath.Join(dir, "store.json"),
		data: Data{Agents: map[string]*model.Agent{}, Tasks: map[string]*model.Task{}, NextEventID: 1},
	}
	b, err := os.ReadFile(s.path)
	switch {
	case err == nil && len(b) > 0:
		if err := json.Unmarshal(b, &s.data); err != nil {
			return nil, err
		}
	case err != nil && !os.IsNotExist(err):
		return nil, err
	}
	if s.data.Agents == nil {
		s.data.Agents = map[string]*model.Agent{}
	}
	if s.data.Tasks == nil {
		s.data.Tasks = map[string]*model.Task{}
	}
	if s.data.NextEventID == 0 {
		s.data.NextEventID = 1
	}
	if s.data.Accounts == nil {
		s.data.Accounts = map[string]*model.Account{}
	}
	return s, nil
}

func newID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func (s *Store) saveLocked() error {
	b, err := json.MarshalIndent(s.data, "", "  ")
	if err != nil {
		return err
	}
	tmp := s.path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, s.path)
}

// Agents returns copies of all agents sorted by creation time.
func (s *Store) Agents() []*model.Agent {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]*model.Agent, 0, len(s.data.Agents))
	for _, a := range s.data.Agents {
		c := *a
		c.Skills = cloneAssignments(a.Skills)
		out = append(out, &c)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.Before(out[j].CreatedAt) })
	return out
}

// GetAgent returns a copy of the agent, or nil. Callers change the copy and
// save it with UpsertAgent: the stored agent is never shared, so a request
// changing one can't race with another reading it or with saving the store.
func (s *Store) GetAgent(id string) *model.Agent {
	s.mu.Lock()
	defer s.mu.Unlock()
	a := s.data.Agents[id]
	if a == nil {
		return nil
	}
	c := *a
	c.Skills = cloneAssignments(a.Skills)
	return &c
}

// UpsertAgent inserts or replaces an agent. Only SetAgentSkills and
// DeleteSkill change the assignments of an existing agent.
func (s *Store) UpsertAgent(a *model.Agent) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	c := *a
	if old := s.data.Agents[a.ID]; old != nil {
		c.Skills = old.Skills
	} else {
		c.Skills = cloneAssignments(a.Skills)
	}
	s.data.Agents[a.ID] = &c
	return s.saveLocked()
}

// DeleteAgent removes the agent, its tasks and its events.
func (s *Store) DeleteAgent(id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.data.Agents, id)
	for tid, t := range s.data.Tasks {
		if t.AgentID == id {
			delete(s.data.Tasks, tid)
		}
	}
	evs := s.data.Events[:0]
	for _, e := range s.data.Events {
		if e.AgentID != id {
			evs = append(evs, e)
		}
	}
	s.data.Events = evs
	return s.saveLocked()
}

// TasksFor returns an agent's tasks, newest first.
func (s *Store) TasksFor(agentID string) []*model.Task {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]*model.Task, 0)
	for _, t := range s.data.Tasks {
		if t.AgentID == agentID {
			out = append(out, t)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.After(out[j].CreatedAt) })
	return out
}

// WorkingAgents returns the IDs of agents with a task running or waiting to
// be picked up (their worker claims pending tasks within seconds).
func (s *Store) WorkingAgents() map[string]bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := map[string]bool{}
	for _, t := range s.data.Tasks {
		if t.Status == "running" || t.Status == "pending" {
			out[t.AgentID] = true
		}
	}
	return out
}

// GetTask returns a task or nil.
func (s *Store) GetTask(id string) *model.Task {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.data.Tasks[id]
}

// CreateTask appends a pending task.
func (s *Store) CreateTask(agentID, kind, title, input, source string) (*model.Task, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	t := &model.Task{
		ID:        newID(),
		AgentID:   agentID,
		Kind:      kind,
		Title:     title,
		Input:     input,
		Source:    source,
		Status:    "pending",
		CreatedAt: time.Now().UTC(),
	}
	s.data.Tasks[t.ID] = t
	return t, s.saveLocked()
}

// ClaimNextTask atomically marks the oldest pending task of the agent as
// running and returns it, or nil if there is none.
func (s *Store) ClaimNextTask(agentID string) *model.Task {
	s.mu.Lock()
	defer s.mu.Unlock()
	var oldest *model.Task
	for _, t := range s.data.Tasks {
		if t.AgentID == agentID && t.Status == "pending" {
			if oldest == nil || t.CreatedAt.Before(oldest.CreatedAt) {
				oldest = t
			}
		}
	}
	if oldest == nil {
		return nil
	}
	now := time.Now().UTC()
	oldest.Status = "running"
	oldest.StartedAt = &now
	_ = s.saveLocked()
	return oldest
}

// FinishTask sets the final state of a task.
func (s *Store) FinishTask(id, status, output, errMsg string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	t := s.data.Tasks[id]
	if t == nil {
		return os.ErrNotExist
	}
	now := time.Now().UTC()
	t.Status = status
	t.Output = output
	t.Error = errMsg
	t.FinishedAt = &now
	if s.pruneTasksLocked(t.AgentID) {
		s.pruneEventsLocked(t.AgentID)
	}
	return s.saveLocked()
}

// AppendEvents appends events, assigning IDs and timestamps.
func (s *Store) AppendEvents(agentID, taskID string, evs []model.Event) []model.Event {
	s.mu.Lock()
	defer s.mu.Unlock()
	if taskID != "" {
		// A late event for a pruned (or another agent's) task: drop it
		// rather than keep a log line no task owns.
		if t := s.data.Tasks[taskID]; t == nil || t.AgentID != agentID {
			return []model.Event{}
		}
	}
	out := make([]model.Event, 0, len(evs))
	for i := range evs {
		ev := evs[i]
		ev.ID = s.data.NextEventID
		s.data.NextEventID++
		ev.AgentID = agentID
		if taskID != "" {
			ev.TaskID = taskID
		}
		if ev.TS.IsZero() {
			ev.TS = time.Now().UTC()
		}
		s.data.Events = append(s.data.Events, ev)
		out = append(out, ev)
	}
	if taskID == "" {
		s.pruneEventsLocked(agentID)
	} else {
		s.pruneTaskEventsLocked(taskID)
	}
	_ = s.saveLocked()
	return out
}

// trimTaskEventsLocked drops every task's oldest events beyond
// keepTaskEvents in one pass, reporting whether it dropped any.
func (s *Store) trimTaskEventsLocked() bool {
	drop := map[string]int{}
	for _, e := range s.data.Events {
		if e.TaskID != "" {
			drop[e.TaskID]++
		}
	}
	over := false
	for id, n := range drop {
		drop[id] = n - keepTaskEvents
		over = over || n > keepTaskEvents
	}
	if !over {
		return false
	}
	kept := make([]model.Event, 0, len(s.data.Events))
	for _, e := range s.data.Events {
		if e.TaskID != "" && drop[e.TaskID] > 0 {
			drop[e.TaskID]--
			continue
		}
		kept = append(kept, e)
	}
	s.data.Events = kept
	return true
}

// pruneTaskEventsLocked drops a task's oldest events beyond keepTaskEvents.
func (s *Store) pruneTaskEventsLocked(taskID string) {
	count := 0
	for _, e := range s.data.Events {
		if e.TaskID == taskID {
			count++
		}
	}
	drop := count - keepTaskEvents
	if drop <= 0 {
		return
	}
	kept := make([]model.Event, 0, len(s.data.Events)-drop)
	for _, e := range s.data.Events {
		if e.TaskID == taskID && drop > 0 {
			drop--
			continue
		}
		kept = append(kept, e)
	}
	s.data.Events = kept
}

// RequeueRunningTasks marks tasks stuck in "running" as pending again (their
// worker is gone after a manager/container restart). The LLM context of a
// task is not persisted: a requeued task starts fresh.
func (s *Store) RequeueRunningTasks() []*model.Task {
	return s.requeueRunning("")
}

// RequeueRunningTasksFor requeues only one agent's running tasks (used when
// that agent's container is (re)started).
func (s *Store) RequeueRunningTasksFor(agentID string) []*model.Task {
	return s.requeueRunning(agentID)
}

func (s *Store) requeueRunning(agentID string) []*model.Task {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []*model.Task
	for _, t := range s.data.Tasks {
		if t.Status == "running" && (agentID == "" || t.AgentID == agentID) {
			t.Status = "pending"
			t.StartedAt = nil
			out = append(out, t)
		}
	}
	if len(out) > 0 {
		_ = s.saveLocked()
	}
	return out
}

// TaskEvents returns the events of the agent's newest n saved tasks
// (running or finished, by creation time) and of all its queued (pending)
// ones, which don't count towards n, plus its events not tied to a task since
// the oldest of those n. With n saved tasks or fewer (or n <= 0) it returns
// every event of its tasks and every loose one.
func (s *Store) TaskEvents(agentID string, n int) []model.Event {
	s.mu.Lock()
	defer s.mu.Unlock()
	var saved []*model.Task
	ids := map[string]bool{}
	for _, t := range s.data.Tasks {
		if t.AgentID != agentID {
			continue
		}
		if t.Status == "pending" {
			ids[t.ID] = true
		} else {
			saved = append(saved, t)
		}
	}
	sort.Slice(saved, func(i, j int) bool { return saved[i].CreatedAt.After(saved[j].CreatedAt) })
	var from time.Time // loose events since then; zero = all
	if n > 0 && len(saved) > n {
		from = saved[n-1].CreatedAt
		saved = saved[:n]
	}
	for _, t := range saved {
		ids[t.ID] = true
	}
	out := make([]model.Event, 0)
	for _, e := range s.data.Events {
		if e.AgentID == agentID && (ids[e.TaskID] || e.TaskID == "" && !e.TS.Before(from)) {
			out = append(out, e)
		}
	}
	return out
}

// EventsSince returns the agent's events with ID > since, in order.
func (s *Store) EventsSince(agentID string, since int64) []model.Event {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]model.Event, 0)
	for _, e := range s.data.Events {
		if e.AgentID == agentID && e.ID > since {
			out = append(out, e)
		}
	}
	return out
}
