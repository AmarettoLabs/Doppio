package api

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"compress/gzip"
	"encoding/json"
	"fmt"
	"mime/multipart"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/AmarettoLabs/Doppio/internal/model"
	"github.com/AmarettoLabs/Doppio/internal/runtime"
)

const reviewSkill = "---\nname: code-review\ndescription: >-\n  Review a pull request.\n---\nCheck the diff.\n"

func TestSkillValidation(t *testing.T) {
	srv, _ := newTestServer(t, "")
	h := srv.Handler()
	many := map[string]string{"SKILL.md": reviewSkill}
	for i := range maxSkillFiles {
		many[fmt.Sprintf("file-%d.txt", i)] = ""
	}
	for name, files := range map[string]map[string]string{
		"too many files":         many,
		"missing":                {},
		"bad yaml":               {"SKILL.md": "---\nname: [bad\n---"},
		"bad slug":               {"SKILL.md": "---\nname: Bad\ndescription: Test\n---"},
		"missing description":    {"SKILL.md": "---\nname: good\n---"},
		"wrong description type": {"SKILL.md": "---\nname: good\ndescription: 123\n---"},
		"traversal":              {"SKILL.md": reviewSkill, "docs/../outside": "bad"},
		"absolute":               {"SKILL.md": reviewSkill, "/outside": "bad"},
		"binary":                 {"SKILL.md": reviewSkill, "image.png": "\x00binary"},
		"collision":              {"SKILL.md": reviewSkill, "docs": "file", "docs/note": "other file"},
		"too large":              {"SKILL.md": reviewSkill, "reference": strings.Repeat("a", maxSkillBytes)},
	} {
		t.Run(name, func(t *testing.T) {
			rec := do(h, "POST", "/api/skills", "", mustJSON(map[string]any{"files": files}))
			if rec.Code != 400 {
				t.Fatalf("got %d, want 400: %s", rec.Code, rec.Body)
			}
		})
	}
}

func TestSkillArchives(t *testing.T) {
	for _, tc := range []struct {
		name    string
		ext     string
		root    string
		extra   string
		symlink bool
		want    int
	}{
		{"zip", ".zip", "code-review/", "", false, 201},
		{"tar", ".tar.gz", "code-review/", "", false, 201},
		{"tar root", ".tar.gz", "./", "", false, 201},
		{"zip traversal", ".zip", "code-review/", "../outside", false, 400},
		{"zip symlink", ".zip", "code-review/", "code-review/link/", true, 400},
		{"tar symlink", ".tar.gz", "code-review/", "code-review/link", true, 400},
		{"name mismatch", ".zip", "other/", "", false, 400},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var archive bytes.Buffer
			switch tc.ext {
			case ".zip":
				z := zip.NewWriter(&archive)
				f, err := z.Create(tc.root + "SKILL.md")
				if err != nil {
					t.Fatal(err)
				}
				if _, err := f.Write([]byte(reviewSkill)); err != nil {
					t.Fatal(err)
				}
				if tc.extra != "" {
					header := &zip.FileHeader{Name: tc.extra}
					if tc.symlink {
						header.CreatorVersion = 3 << 8
						header.ExternalAttrs = 0o120777 << 16
					}
					if _, err := z.CreateHeader(header); err != nil {
						t.Fatal(err)
					}
				}
				if err := z.Close(); err != nil {
					t.Fatal(err)
				}
			case ".tar.gz":
				gz := gzip.NewWriter(&archive)
				tr := tar.NewWriter(gz)
				if err := tr.WriteHeader(&tar.Header{Name: tc.root + "SKILL.md", Mode: 0o644, Size: int64(len(reviewSkill))}); err != nil {
					t.Fatal(err)
				}
				if _, err := tr.Write([]byte(reviewSkill)); err != nil {
					t.Fatal(err)
				}
				if tc.symlink {
					if err := tr.WriteHeader(&tar.Header{Name: tc.extra, Typeflag: tar.TypeSymlink, Linkname: "SKILL.md"}); err != nil {
						t.Fatal(err)
					}
				}
				if err := tr.Close(); err != nil {
					t.Fatal(err)
				}
				if err := gz.Close(); err != nil {
					t.Fatal(err)
				}
			}
			var body bytes.Buffer
			m := multipart.NewWriter(&body)
			part, err := m.CreateFormFile("archive", "skill"+tc.ext)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := archive.WriteTo(part); err != nil {
				t.Fatal(err)
			}
			if err := m.Close(); err != nil {
				t.Fatal(err)
			}
			req := httptest.NewRequest("POST", "/api/skills", &body)
			req.Header.Set("Content-Type", m.FormDataContentType())
			rec := httptest.NewRecorder()
			srv, _ := newTestServer(t, "")
			srv.Handler().ServeHTTP(rec, req)
			if rec.Code != tc.want {
				t.Fatalf("got %d, want %d: %s", rec.Code, tc.want, rec.Body)
			}
		})
	}
}

func TestSkillAssignmentAndDelivery(t *testing.T) {
	srv, st := newTestServer(t, "")
	h := srv.Handler()
	for _, id := range []string{"first", "second"} {
		if err := st.UpsertAgent(&model.Agent{ID: id, Status: "running", ContainerID: "container-" + id}); err != nil {
			t.Fatal(err)
		}
	}
	create := func(text string, want int) model.Skill {
		t.Helper()
		rec := do(h, "POST", "/api/skills", "", mustJSON(map[string]any{"files": map[string]string{"SKILL.md": text}}))
		if rec.Code != want {
			t.Fatalf("got %d, want %d: %s", rec.Code, want, rec.Body)
		}
		var skill model.Skill
		if err := json.Unmarshal(rec.Body.Bytes(), &skill); err != nil {
			t.Fatal(err)
		}
		return skill
	}
	review := create(reviewSkill, 201)
	create(reviewSkill, 400)
	release := create(strings.Replace(reviewSkill, "code-review", "release", 1), 201)
	set := func(agent, skill, repo string) {
		t.Helper()
		body := mustJSON(map[string]any{"skills": []model.SkillAssignment{{
			SkillID: skill, Triggers: []model.Trigger{"review_requests"}, Repos: []string{repo},
		}}})
		if rec := do(h, "PATCH", "/api/agents/"+agent+"/skills", "", body); rec.Code != 204 {
			t.Fatalf("set: %d %s", rec.Code, rec.Body)
		}
	}
	set("first", review.ID, "group/subgroup/project")
	set("second", release.ID, "org/*")
	updatedBody := mustJSON(map[string]any{"files": map[string]string{"SKILL.md": reviewSkill + "Check tests.\n"}})
	rec := do(h, "PATCH", "/api/skills/"+review.ID, "", updatedBody)
	if rec.Code != 200 {
		t.Fatalf("update: %d %s", rec.Code, rec.Body)
	}
	get := do(h, "GET", "/api/skills/"+review.ID, "", "")
	var edited model.Skill
	if err := json.Unmarshal(get.Body.Bytes(), &edited); get.Code != 200 || err != nil {
		t.Fatalf("get: %d %s", get.Code, get.Body)
	}
	if edited.ID != review.ID || edited.Hash == review.Hash || !edited.CreatedAt.Equal(review.CreatedAt) {
		t.Fatalf("update did not change the version: %+v", edited)
	}
	for _, payload := range []string{
		`{"skills":[{"skillId":"missing"}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","triggers":["unknown"]}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","repos":["org/[!a]"]}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","repos":["org/a]"]}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","repos":["org/a\\\\b"]}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","repos":["project"]}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","repos":["group//project"]}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","repos":["/group/project"]}]}`,
		`{"skills":[{"skillId":"` + review.ID + `","repos":["group/project/"]}]}`,
	} {
		if rec := do(h, "PATCH", "/api/agents/first/skills", "", payload); rec.Code != 400 {
			t.Fatalf("invalid assignment: %d %s", rec.Code, rec.Body)
		}
	}
	if agent := st.GetAgent("first"); agent.RestartPending || agent.ContainerID != "container-first" {
		t.Fatalf("changing skills affected the container: %+v", agent)
	}
	skills := func(id, tokenFor string, want int) []model.AssignedSkill {
		t.Helper()
		req := httptest.NewRequest("GET", "/api/internal/agents/"+id+"/skills", nil)
		req.Header.Set("X-Manager-Token", runtime.AgentToken(srv.managerToken, tokenFor))
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != want {
			t.Fatalf("got %d, want %d: %s", rec.Code, want, rec.Body)
		}
		var out []model.AssignedSkill
		if want == 200 {
			if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
				t.Fatal(err)
			}
		}
		return out
	}
	skills("first", "second", 401)
	got := skills("first", "first", 200)
	if len(got) != 1 || got[0].SkillID != review.ID || got[0].Hash != edited.Hash ||
		got[0].Files["SKILL.md"] != edited.Files["SKILL.md"] || len(got[0].Repos) != 1 || got[0].Repos[0] != "group/subgroup/project" {
		t.Fatalf("unexpected delivery: %+v", got)
	}
	stale := st.GetAgent("first")
	if rec := do(h, "DELETE", "/api/skills/"+review.ID, "", ""); rec.Code != 204 {
		t.Fatalf("delete: %d %s", rec.Code, rec.Body)
	}
	if err := st.UpsertAgent(stale); err != nil {
		t.Fatal(err)
	}
	if len(skills("first", "first", 200)) != 0 || len(st.GetAgent("first").Skills) != 0 ||
		len(skills("second", "second", 200)) != 1 {
		t.Fatal("delete did not remove only the deleted skill's assignments")
	}
}
