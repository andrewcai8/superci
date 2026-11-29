// Package registry is the machine's Docker Hub mirror: a registry v2 server on the loopback that Docker's daemon lists in
// registry-mirrors, and that answers each Docker Hub name from our ECR in the machine's region with the instance role's
// token. Docker asks a mirror before Docker Hub and takes Docker Hub on any error the mirror answers, so a name the
// mirror does not map, an image ECR does not hold, or an ECR that is down costs one quick error and the pull Docker
// makes today.
//
//	library/<name>  ->  ecr-public/docker/library/<name>   the pull-through cache of ECR Public's copy of Docker's official images
//	<ns>/<name>     ->  dockerhub/<ns>/<name>              the images pull/deploy/ecr-sync.sh copies by digest (oven/bun, ...)
//
// Only GET and HEAD of /v2/, a manifest and a blob are served. Redirects are passed on, not followed: ECR answers a blob
// with a 307 to S3, which Docker then reads itself, so a layer's bytes never pass through here.
package registry

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"
)

// Prefixes of the ECR repositories the mirror reads; pull/deploy/ecr-mirror.sh creates the rule, template and
// repositories under them, and the machine role's ecr-mirror policy grants reads on exactly these.
const (
	PullThroughPrefix = "ecr-public/docker/library/"
	CopiedPrefix      = "dockerhub/"
)

// A Docker Hub name: one or two lowercase path components (the daemon sends an official image as library/<name>).
var component = regexp.MustCompile(`^[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*$`)

// Repository is the ECR repository a Docker Hub name is read from, or "" for a name the mirror does not serve.
func Repository(name string) string {
	parts := strings.Split(name, "/")
	if len(parts) != 2 || !component.MatchString(parts[0]) || !component.MatchString(parts[1]) {
		return ""
	}
	if parts[0] == "library" {
		return PullThroughPrefix + parts[1]
	}
	return CopiedPrefix + name
}

var (
	reference = regexp.MustCompile(`^(?:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}|[a-z0-9]+(?:[.+_-][a-z0-9]+)*:[A-Fa-f0-9]{32,})$`)
	digest    = regexp.MustCompile(`^[a-z0-9]+(?:[.+_-][a-z0-9]+)*:[A-Fa-f0-9]{32,}$`)
)

// route splits /v2/<name>/manifests/<reference> and /v2/<name>/blobs/<digest>; ok is false for any other path.
func route(path string) (name, kind, ref string, ok bool) {
	rest, found := strings.CutPrefix(path, "/v2/")
	if !found {
		return "", "", "", false
	}
	for _, k := range []string{"manifests", "blobs"} {
		if i := strings.LastIndex(rest, "/"+k+"/"); i > 0 {
			name, ref = rest[:i], rest[i+len(k)+2:]
			if k == "blobs" && !digest.MatchString(ref) || k == "manifests" && !reference.MatchString(ref) {
				return "", "", "", false
			}
			return name, k, ref, true
		}
	}
	return "", "", "", false
}

// Token is what ECR's GetAuthorizationToken answers: a Basic credential for the registry at Endpoint until Expires.
type Token struct {
	Auth     string // base64 of AWS:<password>, sent as Authorization: Basic <Auth>
	Endpoint string // https://<account>.dkr.ecr.<region>.amazonaws.com
	Expires  time.Time
}

// Source fetches a new token.
type Source func(context.Context) (Token, error)

// Tokens keeps one token and fetches a new one when it is within Refresh of its expiry, or after ECR refused it. A
// failed fetch is not tried again for Backoff, so a role without the right or an ECR that is down answers each pull at
// once (and Docker goes to Docker Hub) instead of each pull waiting on its own failing call.
type Tokens struct {
	Source  Source
	Refresh time.Duration // fetch again this long before Expires
	Backoff time.Duration // after a failed fetch, answer its error for this long without fetching
	Timeout time.Duration // a fetch's own limit
	Now     func() time.Time

	mu       sync.Mutex
	cur      Token
	failedAt time.Time
	failed   error
	fetches  int
}

// Get answers a token valid for at least Refresh more, fetching one when needed.
func (t *Tokens) Get(_ context.Context) (Token, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	now := t.Now()
	if t.cur.Auth != "" && now.Before(t.cur.Expires.Add(-t.Refresh)) {
		return t.cur, nil
	}
	if t.failed != nil && now.Sub(t.failedAt) < t.Backoff {
		return Token{}, t.failed
	}
	// The fetch is the mirror's, not the request's: a Docker client that goes away mid-fetch must not be recorded as
	// ECR failing, which would answer every pull inside the backoff with that cancellation.
	ctx, cancel := context.WithTimeout(context.Background(), t.Timeout)
	defer cancel()
	t.fetches++
	tok, err := t.Source(ctx)
	if err == nil && (tok.Auth == "" || tok.Endpoint == "") {
		err = errors.New("ECR answered a token without a credential or an endpoint")
	}
	if err != nil {
		// The backoff counts from when the fetch ended. Counted from its start, a fetch that hung for Timeout (as long as
		// Backoff) would leave no backoff at all, and every queued pull would wait out its own hung fetch in turn.
		t.failed, t.failedAt = fmt.Errorf("ECR token: %w", err), t.Now()
		return Token{}, t.failed
	}
	t.cur, t.failed = tok, nil
	return tok, nil
}

// Drop forgets tok after ECR refused it, so the next Get fetches a new one.
func (t *Tokens) Drop(tok Token) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.cur == tok {
		t.cur = Token{}
	}
}

// Fetches is how many times Get called the source.
func (t *Tokens) Fetches() int {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.fetches
}

// Mirror is the http.Handler Docker's daemon reaches.
type Mirror struct {
	Tokens *Tokens
	Client *http.Client // must not follow redirects (see NewClient)
	Log    *log.Logger
}

// NewClient is the client the mirror reaches ECR with: it passes redirects on, asks for no compression (a manifest's
// bytes are its digest), and gives up on ECR quickly enough that Docker's fallback to Docker Hub comes in seconds.
func NewClient(header time.Duration) *http.Client {
	return &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		Transport: &http.Transport{
			Proxy:                 http.ProxyFromEnvironment,
			DialContext:           (&net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
			TLSHandshakeTimeout:   5 * time.Second,
			ResponseHeaderTimeout: header,
			DisableCompression:    true,
			MaxIdleConnsPerHost:   16,
			IdleConnTimeout:       90 * time.Second,
		},
	}
}

// Headers of Docker's request passed to ECR.
var forward = []string{"Accept", "Range", "If-None-Match", "User-Agent"}

// Headers of ECR's answer passed to Docker.
var answer = []string{"Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Docker-Content-Digest", "Docker-Distribution-Api-Version", "Etag", "Location", "Last-Modified"}

func (m *Mirror) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		refuse(w, http.StatusMethodNotAllowed, "UNSUPPORTED", "this mirror only reads")
		return
	}
	w.Header().Set("Docker-Distribution-Api-Version", "registry/2.0")
	if r.URL.Path == "/v2/" || r.URL.Path == "/v2" {
		w.WriteHeader(http.StatusOK)
		return
	}
	began := time.Now()
	name, kind, ref, ok := route(r.URL.Path)
	repo := ""
	if ok {
		repo = Repository(name)
	}
	if repo == "" {
		refuse(w, http.StatusNotFound, "NAME_UNKNOWN", "not a name this mirror serves")
		return
	}
	status, err := m.relay(w, r, repo, kind, ref)
	ms := time.Since(began).Milliseconds()
	if err != nil {
		m.Log.Printf("registry: %s %s:%s -> %s: %d in %d ms: %v", r.Method, name, ref, repo, status, ms, err)
		return
	}
	if kind == "manifests" || status >= 300 && status != http.StatusTemporaryRedirect {
		m.Log.Printf("registry: %s %s %s:%s -> %s: %d in %d ms", r.Method, kind, name, ref, repo, status, ms)
	}
}

// relay asks ECR once, and once more with a new token when ECR refuses the one it has.
func (m *Mirror) relay(w http.ResponseWriter, r *http.Request, repo, kind, ref string) (int, error) {
	for attempt := 0; ; attempt++ {
		tok, err := m.Tokens.Get(r.Context())
		if err != nil {
			refuse(w, http.StatusServiceUnavailable, "UNAVAILABLE", "no ECR token")
			return http.StatusServiceUnavailable, err
		}
		req, err := http.NewRequestWithContext(r.Context(), r.Method, tok.Endpoint+"/v2/"+repo+"/"+kind+"/"+ref, nil)
		if err != nil {
			refuse(w, http.StatusBadGateway, "UNAVAILABLE", "bad request to ECR")
			return http.StatusBadGateway, err
		}
		for _, h := range forward {
			if v := r.Header.Values(h); len(v) > 0 {
				req.Header[h] = v
			}
		}
		req.Header.Set("Authorization", "Basic "+tok.Auth)
		resp, err := m.Client.Do(req)
		if err != nil {
			refuse(w, http.StatusBadGateway, "UNAVAILABLE", "ECR did not answer")
			return http.StatusBadGateway, err
		}
		if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
			io.Copy(io.Discard, io.LimitReader(resp.Body, 64<<10))
			resp.Body.Close()
			m.Tokens.Drop(tok)
			if attempt == 0 {
				continue
			}
			// Not passed on as 401: Docker would ask the loopback for a login it has none of. Any error sends it to Docker Hub.
			refuse(w, http.StatusBadGateway, "DENIED", "ECR refused the machine's token")
			return http.StatusBadGateway, fmt.Errorf("ECR answered %d twice", resp.StatusCode)
		}
		defer resp.Body.Close()
		for _, h := range answer {
			if v := resp.Header.Values(h); len(v) > 0 {
				w.Header()[h] = v
			}
		}
		w.WriteHeader(resp.StatusCode)
		if r.Method == http.MethodHead {
			return resp.StatusCode, nil
		}
		if _, err := io.Copy(w, resp.Body); err != nil {
			return resp.StatusCode, fmt.Errorf("streaming the body: %w", err)
		}
		return resp.StatusCode, nil
	}
}

// refuse answers a registry error body, which Docker reads as a reason to try the next endpoint (Docker Hub).
func refuse(w http.ResponseWriter, status int, code, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(map[string]any{"errors": []map[string]string{{"code": code, "message": msg}}})
}
