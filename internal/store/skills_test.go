package store

import (
	"errors"
	"os"
	"testing"

	"github.com/AmarettoLabs/Doppio/internal/model"
)

func TestSkillsCRUD(t *testing.T) {
	dir := t.TempDir()
	s, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	input := model.Skill{Name: "review", Hash: "first", Files: map[string]string{"SKILL.md": "original"}}
	created, err := s.SaveSkill("", input)
	if err != nil {
		t.Fatal(err)
	}
	if created.ID == "" || created.CreatedAt.IsZero() || created.UpdatedAt.IsZero() {
		t.Fatalf("missing metadata: %+v", created)
	}
	if _, err := s.SaveSkill("", input); !errors.Is(err, ErrSkillNameTaken) {
		t.Fatalf("duplicate name: %v", err)
	}
	input.Files["SKILL.md"] = "edited"
	if got := s.GetSkill(created.ID).Files["SKILL.md"]; got != "original" {
		t.Fatalf("store shared its files: %q", got)
	}
	input.Hash = "second"
	updated, err := s.SaveSkill(created.ID, input)
	if err != nil {
		t.Fatal(err)
	}
	if updated.CreatedAt != created.CreatedAt || updated.Hash == created.Hash {
		t.Fatalf("unexpected update: %+v", updated)
	}
	s, err = Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	list := s.Skills()
	if len(list) != 1 || list[0].ID != created.ID || list[0].Files["SKILL.md"] != "edited" {
		t.Fatalf("unexpected persisted skills: %+v", list)
	}
	if err := s.DeleteSkill(created.ID); err != nil {
		t.Fatal(err)
	}
	if len(s.Skills()) != 0 || s.GetSkill(created.ID) != nil || !errors.Is(s.DeleteSkill(created.ID), os.ErrNotExist) {
		t.Fatal("deleted skill still exists")
	}
}
