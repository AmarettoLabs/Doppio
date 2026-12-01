package store

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"path"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/AmarettoLabs/Doppio/internal/model"
)

var ErrSkillNameTaken = errors.New("skill name already exists")
var ErrSkillAssignment = errors.New("invalid skill assignment")

func cloneSkill(skill *model.Skill) *model.Skill {
	if skill == nil {
		return nil
	}
	copy := *skill
	copy.Files = maps.Clone(skill.Files)
	return &copy
}

func cloneAssignments(assignments []model.SkillAssignment) []model.SkillAssignment {
	out := slices.Clone(assignments)
	for i := range out {
		out[i].Triggers = slices.Clone(out[i].Triggers)
		out[i].Repos = slices.Clone(out[i].Repos)
	}
	return out
}

func (s *Store) Skills() []*model.Skill {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]*model.Skill, 0, len(s.data.Skills))
	for _, skill := range s.data.Skills {
		out = append(out, cloneSkill(skill))
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}

func (s *Store) GetSkill(id string) *model.Skill {
	s.mu.Lock()
	defer s.mu.Unlock()
	return cloneSkill(s.data.Skills[id])
}

func (s *Store) SaveSkill(id string, skill model.Skill) (*model.Skill, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	old := s.data.Skills[id]
	if id != "" && old == nil {
		return nil, os.ErrNotExist
	}
	for _, existing := range s.data.Skills {
		if existing.ID != id && existing.Name == skill.Name {
			return nil, ErrSkillNameTaken
		}
	}
	now := time.Now().UTC()
	if old == nil {
		id = newID()
		skill.CreatedAt = now
	} else {
		skill.CreatedAt = old.CreatedAt
	}
	skill.ID, skill.UpdatedAt = id, now
	if s.data.Skills == nil {
		s.data.Skills = make(map[string]*model.Skill)
	}
	s.data.Skills[id] = cloneSkill(&skill)
	if err := s.saveLocked(); err != nil {
		if old == nil {
			delete(s.data.Skills, id)
		} else {
			s.data.Skills[id] = old
		}
		return nil, err
	}
	return cloneSkill(&skill), nil
}

func (s *Store) DeleteSkill(id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	skill := s.data.Skills[id]
	if skill == nil {
		return os.ErrNotExist
	}
	delete(s.data.Skills, id)
	previous := make(map[string][]model.SkillAssignment)
	for agentID, agent := range s.data.Agents {
		if slices.ContainsFunc(agent.Skills, func(a model.SkillAssignment) bool { return a.SkillID == id }) {
			previous[agentID] = agent.Skills
			agent.Skills = slices.DeleteFunc(slices.Clone(agent.Skills), func(a model.SkillAssignment) bool {
				return a.SkillID == id
			})
		}
	}
	if err := s.saveLocked(); err != nil {
		s.data.Skills[id] = skill
		for agentID, assignments := range previous {
			s.data.Agents[agentID].Skills = assignments
		}
		return err
	}
	return nil
}

func (s *Store) SetAgentSkills(id string, assignments []model.SkillAssignment) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	agent := s.data.Agents[id]
	if agent == nil {
		return os.ErrNotExist
	}
	seen := make(map[string]bool)
	for _, a := range assignments {
		if s.data.Skills[a.SkillID] == nil || seen[a.SkillID] {
			return fmt.Errorf("%w: unknown or duplicate skill %q", ErrSkillAssignment, a.SkillID)
		}
		seen[a.SkillID] = true
		for _, trigger := range a.Triggers {
			if trigger != "portal" && !model.ValidTrigger(trigger) {
				return fmt.Errorf("%w: unknown trigger %q", ErrSkillAssignment, trigger)
			}
		}
		for _, repo := range a.Repos {
			owner, name, ok := strings.Cut(repo, "/")
			if _, err := path.Match(repo, ""); err != nil || !ok || owner == "" || name == "" || strings.Contains(name, "/") || strings.Contains(repo, "\\") {
				return fmt.Errorf("%w: expected an owner/name glob, got %q", ErrSkillAssignment, repo)
			}
		}
	}
	old, updated := agent.Skills, agent.UpdatedAt
	agent.Skills, agent.UpdatedAt = cloneAssignments(assignments), time.Now().UTC()
	if err := s.saveLocked(); err != nil {
		agent.Skills, agent.UpdatedAt = old, updated
		return err
	}
	return nil
}

func (s *Store) AgentSkills(id string) []model.AssignedSkill {
	s.mu.Lock()
	defer s.mu.Unlock()
	agent := s.data.Agents[id]
	if agent == nil {
		return nil
	}
	out := make([]model.AssignedSkill, 0, len(agent.Skills))
	for _, assignment := range cloneAssignments(agent.Skills) {
		if skill := s.data.Skills[assignment.SkillID]; skill != nil {
			out = append(out, model.AssignedSkill{Skill: *cloneSkill(skill), SkillAssignment: assignment})
		}
	}
	return out
}
