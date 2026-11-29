package registry

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
)

// PointDocker makes mirror the first of registry-mirrors in Docker's daemon.json at path, keeping every other setting
// the file has and any other mirror after it; a missing file becomes one that holds only this. It answers whether the
// file changed, so the caller reloads a running daemon only then (registry-mirrors is one of the settings dockerd
// takes again on SIGHUP). The file is replaced by rename, so dockerd never reads half of it.
func PointDocker(path, mirror string) (bool, error) {
	conf := map[string]any{}
	raw, err := os.ReadFile(path)
	switch {
	case errors.Is(err, fs.ErrNotExist):
	case err != nil:
		return false, err
	case len(bytes.TrimSpace(raw)) > 0:
		if err := json.Unmarshal(raw, &conf); err != nil {
			return false, fmt.Errorf("%s is not a JSON object, left as it is: %w", path, err)
		}
	}
	list := []any{mirror}
	if have, ok := conf["registry-mirrors"].([]any); ok {
		for _, m := range have {
			if m != mirror {
				list = append(list, m)
			}
		}
	} else if v, ok := conf["registry-mirrors"]; ok && v != nil {
		return false, fmt.Errorf("%s has registry-mirrors %v, not a list: left as it is", path, v)
	}
	if have, ok := conf["registry-mirrors"].([]any); ok && len(have) > 0 && have[0] == mirror && len(have) == len(list) {
		return false, nil
	}
	conf["registry-mirrors"] = list
	out, err := json.MarshalIndent(conf, "", "  ")
	if err != nil {
		return false, err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return false, err
	}
	tmp := path + ".superci"
	if err := os.WriteFile(tmp, append(out, '\n'), 0o644); err != nil {
		return false, err
	}
	return true, os.Rename(tmp, path)
}
