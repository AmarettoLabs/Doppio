package model

import "time"

type Skill struct {
	ID          string            `json:"id"`
	Name        string            `json:"name"`
	Description string            `json:"description"`
	Files       map[string]string `json:"files"`
	Hash        string            `json:"hash"`
	CreatedAt   time.Time         `json:"createdAt"`
	UpdatedAt   time.Time         `json:"updatedAt"`
}

type SkillAssignment struct {
	SkillID  string    `json:"skillId"`
	Triggers []Trigger `json:"triggers,omitempty"`
	Repos    []string  `json:"repos,omitempty"`
}

type AssignedSkill struct {
	Skill
	SkillAssignment
}
