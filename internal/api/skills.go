package api

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/AmarettoLabs/Doppio/internal/model"
	"github.com/AmarettoLabs/Doppio/internal/store"
	"go.yaml.in/yaml/v3"
)

const maxSkillBytes = 1 << 20
const maxSkillFiles = 100

var skillSlug = regexp.MustCompile(`^[a-z0-9]+(-[a-z0-9]+)*$`)

func validSkillPath(name string) bool {
	if name == "." || !fs.ValidPath(name) || len(name) > 1024 ||
		strings.ContainsAny(name, `\:`) || strings.IndexFunc(name, unicode.IsControl) != -1 {
		return false
	}
	for part := range strings.SplitSeq(name, "/") {
		if len(part) > 255 {
			return false
		}
	}
	return true
}

func validateSkill(files map[string]string, directory string) (model.Skill, error) {
	var skill model.Skill
	if len(files) > maxSkillFiles {
		return skill, fmt.Errorf("a skill can contain up to %d files", maxSkillFiles)
	}
	total := 0
	for name, content := range files {
		if !validSkillPath(name) {
			return skill, fmt.Errorf("invalid skill path %q", name)
		}
		for parent := name; strings.Contains(parent, "/"); {
			parent = parent[:strings.LastIndex(parent, "/")]
			if _, exists := files[parent]; exists {
				return skill, fmt.Errorf("file %q cannot also be a directory", parent)
			}
		}
		total += len(content)
		if total > maxSkillBytes {
			return skill, errors.New("skill files exceed 1 MiB")
		}
		if !utf8.ValidString(content) || strings.IndexFunc(content, func(r rune) bool {
			return unicode.IsControl(r) && r != '\n' && r != '\r' && r != '\t'
		}) >= 0 {
			return skill, fmt.Errorf("%q must contain UTF-8 text", name)
		}
	}
	content, ok := files["SKILL.md"]
	if !ok {
		return skill, errors.New("SKILL.md must be at the root of the skill")
	}
	first, rest, ok := strings.Cut(strings.ReplaceAll(content, "\r\n", "\n"), "\n")
	if first != "---" || !ok {
		return skill, errors.New("SKILL.md must begin with YAML frontmatter")
	}
	var lines []string
	closed := false
	for line := range strings.SplitSeq(rest, "\n") {
		if line == "---" {
			closed = true
			break
		}
		lines = append(lines, line)
	}
	if !closed {
		return skill, errors.New("SKILL.md frontmatter needs a closing ---")
	}
	var fields map[string]yaml.Node
	decoder := yaml.NewDecoder(strings.NewReader(strings.Join(lines, "\n")))
	if err := decoder.Decode(&fields); err != nil || decoder.Decode(new(yaml.Node)) != io.EOF {
		return skill, errors.New("SKILL.md frontmatter must be a YAML mapping")
	}
	name, description := fields["name"], fields["description"]
	skill.Name = name.Value
	skill.Description = strings.TrimSpace(description.Value)
	if name.Tag != "!!str" || len(skill.Name) > 64 || !skillSlug.MatchString(skill.Name) {
		return skill, errors.New("skill name must be a lowercase slug of up to 64 characters")
	}
	if directory != "" && directory != skill.Name {
		return skill, errors.New("skill directory must match the frontmatter name")
	}
	if description.Tag != "!!str" || skill.Description == "" || utf8.RuneCountInString(skill.Description) > 1024 {
		return skill, errors.New("description must contain 1 to 1024 characters")
	}
	skill.Files = files
	encoded, err := json.Marshal(files)
	if err != nil {
		return skill, err
	}
	skill.Hash = fmt.Sprintf("%x", sha256.Sum256(encoded))
	return skill, nil
}

// readSkillArchive accepts files at the root or inside a single skill directory.
func readSkillArchive(data []byte, filename string) (map[string]string, string, error) {
	files := make(map[string]string)
	remaining := int64(maxSkillBytes)
	entries := make(map[string]bool)
	add := func(name string, dir bool, r io.Reader) error {
		if dir && (name == "." || name == "./") {
			return nil
		}
		name = strings.TrimPrefix(name, "./")
		if dir {
			name = strings.TrimSuffix(name, "/")
		}
		if !validSkillPath(name) {
			return fmt.Errorf("invalid archive path %q", name)
		}
		if _, exists := entries[name]; exists {
			return fmt.Errorf("duplicate archive path %q", name)
		}
		entries[name] = dir
		if len(entries) > 4*maxSkillFiles {
			return errors.New("too many archive entries")
		}
		if dir {
			return nil
		}
		if len(files) >= maxSkillFiles {
			return fmt.Errorf("a skill can contain up to %d files", maxSkillFiles)
		}
		b, err := io.ReadAll(io.LimitReader(r, remaining+1))
		if err != nil {
			return err
		}
		remaining -= int64(len(b))
		if remaining < 0 {
			return errors.New("skill files exceed 1 MiB")
		}
		files[name] = string(b)
		return nil
	}
	switch {
	case strings.HasSuffix(filename, ".zip"):
		z, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
		if err != nil {
			return nil, "", err
		}
		for _, f := range z.File {
			if f.Mode().Type() == fs.ModeDir {
				err = add(f.Name, true, nil)
			} else if f.Mode().IsRegular() {
				r, openErr := f.Open()
				if openErr != nil {
					return nil, "", openErr
				}
				err = add(f.Name, false, r)
				r.Close()
			} else {
				return nil, "", errors.New("archive may contain only regular files and directories")
			}
			if err != nil {
				return nil, "", err
			}
		}
	case strings.HasSuffix(filename, ".tar.gz"):
		gz, err := gzip.NewReader(bytes.NewReader(data))
		if err != nil {
			return nil, "", err
		}
		defer gz.Close()
		expanded := &io.LimitedReader{R: gz, N: 4*maxSkillBytes + 1}
		tr := tar.NewReader(expanded)
		for {
			h, err := tr.Next()
			if err == io.EOF {
				break
			}
			if err != nil {
				return nil, "", err
			}
			if h.Typeflag != tar.TypeReg && h.Typeflag != tar.TypeDir {
				return nil, "", errors.New("archive may contain only regular files and directories")
			}
			if err := add(h.Name, h.Typeflag == tar.TypeDir, tr); err != nil {
				return nil, "", err
			}
		}
		if _, err := io.Copy(io.Discard, expanded); err != nil {
			return nil, "", err
		}
		if expanded.N == 0 {
			return nil, "", errors.New("expanded archive exceeds 4 MiB")
		}
	default:
		return nil, "", errors.New("upload a .zip or .tar.gz archive")
	}
	if _, ok := files["SKILL.md"]; ok {
		return files, "", nil
	}
	var directory string
	for name := range files {
		root, rest, ok := strings.Cut(name, "/")
		if ok && rest == "SKILL.md" {
			if directory != "" {
				return nil, "", errors.New("archive must contain one skill directory")
			}
			directory = root
		}
	}
	if directory == "" {
		return nil, "", errors.New("SKILL.md must be at the root of the skill")
	}
	for name := range entries {
		if name != directory && !strings.HasPrefix(name, directory+"/") {
			return nil, "", errors.New("archive must contain one skill directory")
		}
	}
	out := make(map[string]string, len(files))
	for name, content := range files {
		out[strings.TrimPrefix(name, directory+"/")] = content
	}
	return out, directory, nil
}

func (s *Server) handleListSkills(w http.ResponseWriter, r *http.Request) {
	skills := s.store.Skills()
	for _, skill := range skills {
		skill.Files = nil
	}
	writeJSON(w, http.StatusOK, skills)
}

func (s *Server) handleGetSkill(w http.ResponseWriter, r *http.Request) {
	skill := s.store.GetSkill(r.PathValue("id"))
	if skill == nil {
		writeErr(w, http.StatusNotFound, "skill not found")
		return
	}
	writeJSON(w, http.StatusOK, skill)
}

func (s *Server) handleSaveSkill(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	r.Body = http.MaxBytesReader(w, r.Body, 8*maxSkillBytes)
	var files map[string]string
	var directory string
	if id == "" && strings.HasPrefix(r.Header.Get("Content-Type"), "multipart/form-data") {
		if err := r.ParseMultipartForm(2 * maxSkillBytes); err != nil {
			writeErr(w, http.StatusBadRequest, "invalid skill upload: "+err.Error())
			return
		}
		defer r.MultipartForm.RemoveAll()
		file, header, err := r.FormFile("archive")
		if err != nil {
			writeErr(w, http.StatusBadRequest, "archive file is required")
			return
		}
		defer file.Close()
		data, err := io.ReadAll(io.LimitReader(file, 2*maxSkillBytes+1))
		if err != nil || len(data) > 2*maxSkillBytes {
			writeErr(w, http.StatusBadRequest, "could not read archive or it exceeds 2 MiB")
			return
		}
		files, directory, err = readSkillArchive(data, header.Filename)
		if err != nil {
			writeErr(w, http.StatusBadRequest, "invalid skill archive: "+err.Error())
			return
		}
	} else {
		var input struct {
			Files map[string]string `json:"files"`
		}
		body, err := io.ReadAll(r.Body)
		if err != nil || !utf8.Valid(body) || json.Unmarshal(body, &input) != nil {
			writeErr(w, http.StatusBadRequest, "expected a UTF-8 JSON object with skill files (up to 1 MiB of text)")
			return
		}
		files = input.Files
	}
	skill, err := validateSkill(files, directory)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	saved, err := s.store.SaveSkill(id, skill)
	switch {
	case errors.Is(err, os.ErrNotExist):
		writeErr(w, http.StatusNotFound, "skill not found")
	case errors.Is(err, store.ErrSkillNameTaken):
		writeErr(w, http.StatusBadRequest, err.Error())
	case err != nil:
		writeErr(w, http.StatusInternalServerError, err.Error())
	case id == "":
		writeJSON(w, http.StatusCreated, saved)
	default:
		writeJSON(w, http.StatusOK, saved)
	}
}

func (s *Server) handleDeleteSkill(w http.ResponseWriter, r *http.Request) {
	if err := s.store.DeleteSkill(r.PathValue("id")); errors.Is(err, os.ErrNotExist) {
		writeErr(w, http.StatusNotFound, "skill not found")
	} else if err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
	} else {
		w.WriteHeader(http.StatusNoContent)
	}
}

func (s *Server) handleSetAgentSkills(w http.ResponseWriter, r *http.Request) {
	var input struct {
		Skills *[]model.SkillAssignment `json:"skills"`
	}
	if !decode(w, r, &input) {
		return
	}
	if input.Skills == nil {
		writeErr(w, http.StatusBadRequest, "skills array is required")
		return
	}
	if err := s.store.SetAgentSkills(r.PathValue("id"), *input.Skills); errors.Is(err, os.ErrNotExist) {
		writeErr(w, http.StatusNotFound, "agent not found")
	} else if errors.Is(err, store.ErrSkillAssignment) {
		writeErr(w, http.StatusBadRequest, err.Error())
	} else if err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
	} else {
		w.WriteHeader(http.StatusNoContent)
	}
}

func (s *Server) handleInternalSkills(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if !s.checkInternal(w, r, id) {
		return
	}
	skills := s.store.AgentSkills(id)
	if skills == nil {
		writeErr(w, http.StatusNotFound, "agent not found")
		return
	}
	writeJSON(w, http.StatusOK, skills)
}
