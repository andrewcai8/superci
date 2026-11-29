package registry

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
)

func TestRepositoryMapsDockerHubNamesToECR(t *testing.T) {
	for name, want := range map[string]string{
		"library/redis":           "ecr-public/docker/library/redis",
		"library/node":            "ecr-public/docker/library/node",
		"library/swift":           "ecr-public/docker/library/swift",
		"oven/bun":                "dockerhub/oven/bun",
		"chromedp/headless-shell": "dockerhub/chromedp/headless-shell",
		"moby/buildkit":           "dockerhub/moby/buildkit",
		"redis":                   "", // the daemon always sends an official image as library/<name>
		"a/b/c":                   "",
		"Library/redis":           "",
		"library/":                "",
		"../library/redis":        "",
		"library/re dis":          "",
		"":                        "",
	} {
		if got := Repository(name); got != want {
			t.Errorf("Repository(%q) = %q, want %q", name, got, want)
		}
	}
}

func TestRouteSplitsManifestsAndBlobs(t *testing.T) {
	d := "sha256:" + strings.Repeat("ab", 32)
	for path, want := range map[string][3]string{
		"/v2/library/redis/manifests/7-alpine":       {"library/redis", "manifests", "7-alpine"},
		"/v2/library/redis/manifests/" + d:           {"library/redis", "manifests", d},
		"/v2/oven/bun/blobs/" + d:                    {"oven/bun", "blobs", d},
		"/v2/oven/bun/blobs/uploads/":                {},
		"/v2/oven/bun/blobs/latest":                  {},
		"/v2/oven/bun/tags/list":                     {},
		"/v2/library/redis/manifests/../../x":        {},
		"/v1/library/redis/manifests/7-alpine":       {},
		"/v2/library/redis/manifests/" + d + "/more": {},
	} {
		name, kind, ref, ok := route(path)
		if got := [3]string{name, kind, ref}; got != want || ok != (want != [3]string{}) {
			t.Errorf("route(%q) = %v %v, want %v", path, got, ok, want)
		}
	}
}

type clock struct{ now time.Time }

func (c *clock) Now() time.Time { return c.now }

func TestTokensFetchOnceRefreshBeforeExpiryAndBackOffAfterAFailure(t *testing.T) {
	c := &clock{now: time.Unix(1_800_000_000, 0)}
	var fail error
	n := 0
	tk := &Tokens{Refresh: time.Hour, Backoff: 10 * time.Second, Timeout: time.Second, Now: c.Now, Source: func(ctx context.Context) (Token, error) {
		if _, ok := ctx.Deadline(); !ok {
			t.Error("a fetch has no deadline")
		}
		n++
		if fail != nil {
			return Token{}, fail
		}
		return Token{Auth: "tok" + string(rune('0'+n)), Endpoint: "https://ecr.example", Expires: c.now.Add(12 * time.Hour)}, nil
	}}
	ctx := context.Background()
	a, err := tk.Get(ctx)
	if err != nil || a.Auth != "tok1" {
		t.Fatalf("first Get = %v, %v", a, err)
	}
	c.now = c.now.Add(10*time.Hour + 59*time.Minute)
	if b, _ := tk.Get(ctx); b != a || tk.Fetches() != 1 {
		t.Fatalf("a token 1 h 1 m from expiry is fetched again (%d fetches)", tk.Fetches())
	}
	c.now = c.now.Add(2 * time.Minute) // 59 minutes before expiry: within Refresh
	if b, _ := tk.Get(ctx); b.Auth != "tok2" || tk.Fetches() != 2 {
		t.Fatalf("a token within an hour of expiry is not refreshed: %v (%d fetches)", b, tk.Fetches())
	}
	tk.Drop(Token{Auth: "not-the-current-one"})
	b, _ := tk.Get(ctx)
	if b.Auth != "tok2" {
		t.Fatal("Drop of another token dropped the current one")
	}
	tk.Drop(b)
	if b, _ := tk.Get(ctx); b.Auth != "tok3" {
		t.Fatalf("after Drop the token is not fetched again: %v", b)
	}

	// Expired and failing: one fetch, then its error for the backoff, then one more fetch.
	c.now = c.now.Add(13 * time.Hour)
	fail = errors.New("AccessDeniedException")
	before := tk.Fetches()
	for i := 0; i < 5; i++ {
		if _, err := tk.Get(ctx); err == nil || !strings.Contains(err.Error(), "AccessDeniedException") {
			t.Fatalf("Get with a failing source = %v", err)
		}
	}
	if tk.Fetches() != before+1 {
		t.Fatalf("5 Gets inside the backoff made %d fetches, want 1", tk.Fetches()-before)
	}
	c.now = c.now.Add(11 * time.Second)
	fail = nil
	if b, err := tk.Get(ctx); err != nil || tk.Fetches() != before+2 || b.Auth == "" {
		t.Fatalf("after the backoff Get = %v, %v (%d fetches)", b, err, tk.Fetches()-before)
	}
}

// Review round 1 of #130: a fetch that hangs for its whole Timeout (ECR or IMDS not answering) must still leave the full
// Backoff after it, or each queued pull waits out a hung fetch of its own before Docker falls back to Docker Hub.
func TestTokensBackOffCountsFromTheEndOfAHungFetch(t *testing.T) {
	c := &clock{now: time.Unix(1_800_000_000, 0)}
	tk := &Tokens{Refresh: time.Hour, Backoff: 10 * time.Second, Timeout: 10 * time.Second, Now: c.Now, Source: func(ctx context.Context) (Token, error) {
		c.now = c.now.Add(10 * time.Second) // hangs until its deadline
		return Token{}, context.DeadlineExceeded
	}}
	for i := 0; i < 5; i++ {
		if _, err := tk.Get(context.Background()); err == nil {
			t.Fatal("Get with a hanging source answered no error")
		}
	}
	if tk.Fetches() != 1 {
		t.Fatalf("5 Gets after one hung fetch made %d fetches, want 1: the backoff began when the fetch began", tk.Fetches())
	}
	c.now = c.now.Add(9 * time.Second)
	if tk.Get(context.Background()); tk.Fetches() != 1 {
		t.Fatalf("9 s after the hung fetch ended, Get fetched again (%d fetches)", tk.Fetches())
	}
	c.now = c.now.Add(2 * time.Second)
	if tk.Get(context.Background()); tk.Fetches() != 2 {
		t.Fatalf("11 s after the hung fetch ended, Get did not fetch again (%d fetches)", tk.Fetches())
	}
}

// Review round 1 of #130: a pull whose client went away must not be recorded as ECR failing.
func TestTokensACancelledCallerDoesNotPoisonTheBackoff(t *testing.T) {
	tk := &Tokens{Refresh: time.Hour, Backoff: 10 * time.Second, Timeout: time.Second, Now: time.Now, Source: func(ctx context.Context) (Token, error) {
		if err := ctx.Err(); err != nil {
			return Token{}, err
		}
		return Token{Auth: "tok", Endpoint: "https://ecr.example", Expires: time.Now().Add(12 * time.Hour)}, nil
	}}
	gone, cancel := context.WithCancel(context.Background())
	cancel()
	if tok, err := tk.Get(gone); err != nil || tok.Auth != "tok" {
		t.Fatalf("Get for a client already gone = %v, %v: its cancellation reached the fetch", tok, err)
	}
	if tok, err := tk.Get(context.Background()); err != nil || tok.Auth != "tok" {
		t.Fatalf("the next pull = %v, %v", tok, err)
	}
}

func TestTokensRefuseAnEmptyToken(t *testing.T) {
	tk := &Tokens{Refresh: time.Hour, Backoff: time.Second, Timeout: time.Second, Now: time.Now,
		Source: func(context.Context) (Token, error) { return Token{Expires: time.Now().Add(time.Hour)}, nil }}
	if _, err := tk.Get(context.Background()); err == nil {
		t.Fatal("a token without a credential was taken")
	}
}

// fakeECR is ECR's registry API as the mirror sees it: Basic auth with the current token, repositories by name, manifests
// by tag and digest, and blobs either served or redirected to a fake S3.
type fakeECR struct {
	mu       sync.Mutex
	auth     string
	manifest []byte
	digest   string
	blob     []byte
	blobDig  string
	s3       *httptest.Server
	paths    []string
	hang     chan struct{}
}

func (f *fakeECR) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	f.paths = append(f.paths, r.Method+" "+r.URL.Path)
	auth, hang := f.auth, f.hang
	f.mu.Unlock()
	if hang != nil {
		<-hang
		return
	}
	if r.Header.Get("Authorization") != "Basic "+auth {
		w.Header().Set("Www-Authenticate", `Basic realm="https://ecr.example/",service="ecr.amazonaws.com"`)
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	switch r.URL.Path {
	case "/v2/ecr-public/docker/library/redis/manifests/7-alpine", "/v2/ecr-public/docker/library/redis/manifests/" + f.digest,
		"/v2/dockerhub/oven/bun/manifests/1.4.3", "/v2/dockerhub/oven/bun/manifests/" + f.digest:
		if !strings.Contains(r.Header.Get("Accept"), "application/vnd.oci.image.index.v1+json") {
			http.Error(w, "no Accept passed on", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/vnd.oci.image.index.v1+json")
		w.Header().Set("Docker-Content-Digest", f.digest)
		w.Header().Set("Set-Cookie", "not-for-docker=1")
		w.Write(f.manifest)
	case "/v2/ecr-public/docker/library/redis/blobs/" + f.blobDig:
		w.Header().Set("Docker-Content-Digest", f.blobDig)
		w.Write(f.blob)
	case "/v2/dockerhub/oven/bun/blobs/" + f.blobDig:
		http.Redirect(w, r, f.s3.URL+"/layer?X-Amz-Signature=presigned", http.StatusTemporaryRedirect)
	default:
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		w.Write([]byte(`{"errors":[{"code":"NAME_UNKNOWN","message":"The repository does not exist"}]}`))
	}
}

type rig struct {
	ecr    *fakeECR
	ecrSrv *httptest.Server
	tokens *Tokens
	mirror *httptest.Server
	log    *bytes.Buffer
	next   int
}

func newRig(t *testing.T, header time.Duration) *rig {
	t.Helper()
	f := &fakeECR{auth: "QVdTOnRvazE=", manifest: []byte(`{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}`),
		digest: "sha256:" + strings.Repeat("1f", 32), blob: []byte("layer bytes"), blobDig: "sha256:" + strings.Repeat("2e", 32)}
	f.s3 = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			http.Error(w, "S3's presigned URL takes no Authorization", http.StatusBadRequest)
			return
		}
		w.Write(f.blob)
	}))
	t.Cleanup(f.s3.Close)
	r := &rig{ecr: f, log: &bytes.Buffer{}}
	r.ecrSrv = httptest.NewServer(f)
	t.Cleanup(r.ecrSrv.Close)
	r.tokens = &Tokens{Refresh: time.Hour, Backoff: 10 * time.Second, Timeout: 2 * time.Second, Now: time.Now, Source: func(context.Context) (Token, error) {
		r.next++
		return Token{Auth: []string{"QVdTOnRvazE=", "QVdTOnRvazE=", "QVdTOnRvazI="}[min(r.next, 2)], Endpoint: r.ecrSrv.URL, Expires: time.Now().Add(12 * time.Hour)}, nil
	}}
	r.mirror = httptest.NewServer(&Mirror{Tokens: r.tokens, Client: NewClient(header), Log: log.New(r.log, "", 0)})
	t.Cleanup(r.mirror.Close)
	return r
}

const accept = "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"

func get(t *testing.T, c *http.Client, method, url string) (*http.Response, []byte) {
	t.Helper()
	req, _ := http.NewRequest(method, url, nil)
	req.Header.Set("Accept", accept)
	resp, err := c.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, url, err)
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp, b
}

var noFollow = &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}

func TestMirrorServesManifestsAndBlobsFromECRByTagAndByDigest(t *testing.T) {
	r := newRig(t, 5*time.Second)
	f := r.ecr
	resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+"/v2/")
	if resp.StatusCode != 200 || resp.Header.Get("Docker-Distribution-Api-Version") != "registry/2.0" || r.tokens.Fetches() != 0 {
		t.Fatalf("/v2/ = %d %q after %d token fetches; Docker's ping must answer 200 and fetch no token", resp.StatusCode, resp.Header, r.tokens.Fetches())
	}
	for _, path := range []string{"/v2/library/redis/manifests/7-alpine", "/v2/library/redis/manifests/" + f.digest, "/v2/oven/bun/manifests/1.4.3", "/v2/oven/bun/manifests/" + f.digest} {
		resp, body := get(t, http.DefaultClient, "GET", r.mirror.URL+path)
		if resp.StatusCode != 200 || !bytes.Equal(body, f.manifest) || resp.Header.Get("Docker-Content-Digest") != f.digest ||
			resp.Header.Get("Content-Type") != "application/vnd.oci.image.index.v1+json" || resp.Header.Get("Set-Cookie") != "" {
			t.Errorf("GET %s = %d %q %q", path, resp.StatusCode, body, resp.Header)
		}
		head, body := get(t, http.DefaultClient, "HEAD", r.mirror.URL+path)
		if head.StatusCode != 200 || len(body) != 0 || head.Header.Get("Docker-Content-Digest") != f.digest {
			t.Errorf("HEAD %s = %d %q", path, head.StatusCode, head.Header)
		}
	}
	// A blob ECR serves itself streams through; one ECR redirects to S3 is passed on as the redirect, which Docker follows.
	resp, body := get(t, http.DefaultClient, "GET", r.mirror.URL+"/v2/library/redis/blobs/"+f.blobDig)
	if resp.StatusCode != 200 || !bytes.Equal(body, f.blob) {
		t.Errorf("a blob ECR serves = %d %q", resp.StatusCode, body)
	}
	resp, _ = get(t, noFollow, "GET", r.mirror.URL+"/v2/oven/bun/blobs/"+f.blobDig)
	if resp.StatusCode != http.StatusTemporaryRedirect || !strings.HasPrefix(resp.Header.Get("Location"), f.s3.URL+"/layer?") {
		t.Errorf("a blob ECR redirects = %d %q, want the 307 to S3 passed on", resp.StatusCode, resp.Header.Get("Location"))
	}
	resp, body = get(t, http.DefaultClient, "GET", r.mirror.URL+"/v2/oven/bun/blobs/"+f.blobDig)
	if resp.StatusCode != 200 || !bytes.Equal(body, f.blob) {
		t.Errorf("following the redirect = %d %q", resp.StatusCode, body)
	}
	if r.tokens.Fetches() != 1 {
		t.Errorf("%d token fetches for one token's worth of pulls", r.tokens.Fetches())
	}
	for _, p := range f.paths {
		if !strings.Contains(p, "/v2/ecr-public/docker/library/redis/") && !strings.Contains(p, "/v2/dockerhub/oven/bun/") {
			t.Errorf("ECR was asked for %s", p)
		}
	}
}

func TestMirrorFetchesANewTokenWhenECRRefusesTheOneItHas(t *testing.T) {
	r := newRig(t, 5*time.Second)
	if resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+"/v2/library/redis/manifests/7-alpine"); resp.StatusCode != 200 {
		t.Fatalf("first pull = %d", resp.StatusCode)
	}
	r.ecr.mu.Lock()
	r.ecr.auth = "QVdTOnRvazI=" // ECR no longer takes token 1 (expired early, or the role was changed)
	r.ecr.mu.Unlock()
	if resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+"/v2/library/redis/manifests/7-alpine"); resp.StatusCode != 200 || r.tokens.Fetches() != 2 {
		t.Fatalf("after ECR refused the token = %d with %d fetches, want 200 with a second fetch", resp.StatusCode, r.tokens.Fetches())
	}
	r.ecr.mu.Lock()
	r.ecr.auth = "never"
	r.ecr.mu.Unlock()
	resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+"/v2/library/redis/manifests/7-alpine")
	if resp.StatusCode != http.StatusBadGateway || resp.Header.Get("Www-Authenticate") != "" {
		t.Fatalf("ECR refusing every token = %d %q, want 502 and no challenge (Docker has no login for the loopback)", resp.StatusCode, resp.Header)
	}
}

// Docker tries the next endpoint (Docker Hub) on any error a mirror answers. Each way ECR or the role can fail answers an
// error, and does so within the client's limits, so no pull waits on a broken mirror.
func TestMirrorAnswersAnErrorQuicklyWhenECRIsDownSoDockerUsesDockerHub(t *testing.T) {
	path := "/v2/library/redis/manifests/7-alpine"
	t.Run("unmapped name or method", func(t *testing.T) {
		r := newRig(t, 5*time.Second)
		for _, p := range []string{"/v2/a/b/c/manifests/x", "/v2/library/redis/tags/list", "/v1/_ping"} {
			if resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+p); resp.StatusCode != 404 {
				t.Errorf("GET %s = %d, want 404", p, resp.StatusCode)
			}
		}
		if resp, _ := get(t, http.DefaultClient, "POST", r.mirror.URL+"/v2/library/redis/blobs/uploads/"); resp.StatusCode != 405 {
			t.Errorf("POST = %d, want 405", resp.StatusCode)
		}
		if len(r.ecr.paths) != 0 || r.tokens.Fetches() != 0 {
			t.Errorf("an unmapped request reached ECR: %v, %d fetches", r.ecr.paths, r.tokens.Fetches())
		}
	})
	t.Run("an image ECR does not hold", func(t *testing.T) {
		r := newRig(t, 5*time.Second)
		if resp, body := get(t, http.DefaultClient, "GET", r.mirror.URL+"/v2/someone/else/manifests/latest"); resp.StatusCode != 404 || !strings.Contains(string(body), "NAME_UNKNOWN") {
			t.Errorf("an image never copied = %d %s, want ECR's 404", resp.StatusCode, body)
		}
	})
	t.Run("no token", func(t *testing.T) {
		r := newRig(t, 5*time.Second)
		r.tokens.Source = func(context.Context) (Token, error) {
			return Token{}, errors.New("AccessDeniedException: not authorized")
		}
		for i := 0; i < 3; i++ {
			began := time.Now()
			resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+path)
			if resp.StatusCode != 503 || time.Since(began) > time.Second {
				t.Errorf("pull %d with no token = %d in %v, want 503 at once", i, resp.StatusCode, time.Since(began))
			}
		}
		if r.tokens.Fetches() != 1 || !strings.Contains(r.log.String(), "AccessDeniedException") {
			t.Errorf("%d fetches for 3 pulls inside the backoff; log %q", r.tokens.Fetches(), r.log)
		}
	})
	t.Run("ECR refuses connections", func(t *testing.T) {
		r := newRig(t, 5*time.Second)
		l, _ := net.Listen("tcp", "127.0.0.1:0")
		dead := "http://" + l.Addr().String()
		l.Close()
		r.tokens.Source = func(context.Context) (Token, error) {
			return Token{Auth: "x", Endpoint: dead, Expires: time.Now().Add(time.Hour * 12)}, nil
		}
		began := time.Now()
		if resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+path); resp.StatusCode != 502 || time.Since(began) > 2*time.Second {
			t.Errorf("ECR down = %d in %v, want 502 at once", resp.StatusCode, time.Since(began))
		}
	})
	t.Run("ECR hangs", func(t *testing.T) {
		r := newRig(t, 300*time.Millisecond)
		r.ecr.hang = make(chan struct{})
		defer close(r.ecr.hang)
		began := time.Now()
		if resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+path); resp.StatusCode != 502 || time.Since(began) > 3*time.Second {
			t.Errorf("ECR hanging = %d in %v, want 502 at the header limit", resp.StatusCode, time.Since(began))
		}
	})
	t.Run("the token's source hangs", func(t *testing.T) {
		r := newRig(t, 5*time.Second)
		r.tokens.Timeout = 200 * time.Millisecond
		r.tokens.Source = func(ctx context.Context) (Token, error) { <-ctx.Done(); return Token{}, ctx.Err() }
		began := time.Now()
		if resp, _ := get(t, http.DefaultClient, "GET", r.mirror.URL+path); resp.StatusCode != 503 || time.Since(began) > 2*time.Second {
			t.Errorf("a hanging token call = %d in %v, want 503 at the fetch's limit", resp.StatusCode, time.Since(began))
		}
	})
}

func TestECRTokenSignsOneGetAuthorizationTokenCall(t *testing.T) {
	var got *http.Request
	var body []byte
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got = r
		body, _ = io.ReadAll(r.Body)
		if strings.Contains(r.Header.Get("Authorization"), "AKIADENIED") {
			w.WriteHeader(400)
			w.Write([]byte(`{"__type":"AccessDeniedException","message":"not authorized to perform: ecr:GetAuthorizationToken"}`))
			return
		}
		w.Write([]byte(`{"authorizationData":[{"authorizationToken":"QVdTOnNlY3JldA==","expiresAt":1.8000432005E9,"proxyEndpoint":"https://243891825325.dkr.ecr.us-east-2.amazonaws.com"}]}`))
	}))
	defer api.Close()
	cfg := aws.Config{Credentials: static("AKIATEST", "session")}
	tok, err := ECRToken(cfg, "us-east-2", api.URL, api.Client())(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if tok.Auth != "QVdTOnNlY3JldA==" || tok.Endpoint != "https://243891825325.dkr.ecr.us-east-2.amazonaws.com" || tok.Expires.Unix() != 1800043200 {
		t.Errorf("token = %+v", tok)
	}
	if got.Method != "POST" || got.Header.Get("X-Amz-Target") != "AmazonEC2ContainerRegistry_V20150921.GetAuthorizationToken" ||
		got.Header.Get("Content-Type") != "application/x-amz-json-1.1" || string(body) != "{}" ||
		!strings.Contains(got.Header.Get("Authorization"), "Credential=AKIATEST/") || !strings.Contains(got.Header.Get("Authorization"), "/us-east-2/ecr/aws4_request") ||
		got.Header.Get("X-Amz-Security-Token") != "session" {
		t.Errorf("request = %s %q %s", got.Method, got.Header, body)
	}
	cfg.Credentials = static("AKIADENIED", "")
	if _, err := ECRToken(cfg, "us-east-2", api.URL, api.Client())(context.Background()); err == nil || !strings.Contains(err.Error(), "AccessDeniedException") {
		t.Errorf("a refused call = %v", err)
	}
}

func TestPointDockerKeepsTheDaemonsOtherSettings(t *testing.T) {
	const m = "http://127.0.0.1:8258"
	dir := t.TempDir()
	read := func(p string) map[string]any {
		var v map[string]any
		raw, _ := os.ReadFile(p)
		if err := json.Unmarshal(raw, &v); err != nil {
			t.Fatalf("%s: %v (%s)", p, err, raw)
		}
		return v
	}
	missing := filepath.Join(dir, "docker", "daemon.json")
	if changed, err := PointDocker(missing, m); err != nil || !changed {
		t.Fatalf("missing file: %v %v", changed, err)
	}
	if got := read(missing); len(got) != 1 || got["registry-mirrors"].([]any)[0] != m {
		t.Errorf("missing file became %v", got)
	}
	if changed, err := PointDocker(missing, m); err != nil || changed {
		t.Errorf("a file that already says so changed: %v %v", changed, err)
	}

	have := filepath.Join(dir, "have.json")
	os.WriteFile(have, []byte(`{"log-driver":"json-file","log-opts":{"max-size":"10m"},"registry-mirrors":["https://other.example",  "http://127.0.0.1:8258"]}`), 0o644)
	if changed, err := PointDocker(have, m); err != nil || !changed {
		t.Fatalf("existing file: %v %v", changed, err)
	}
	got := read(have)
	if got["log-driver"] != "json-file" || got["log-opts"].(map[string]any)["max-size"] != "10m" {
		t.Errorf("other settings lost: %v", got)
	}
	if ms := got["registry-mirrors"].([]any); len(ms) != 2 || ms[0] != m || ms[1] != "https://other.example" {
		t.Errorf("mirrors = %v, want ours first and the other kept", ms)
	}

	for name, body := range map[string]string{"bad.json": `{not json`, "odd.json": `{"registry-mirrors":"http://x"}`} {
		p := filepath.Join(dir, name)
		os.WriteFile(p, []byte(body), 0o644)
		if _, err := PointDocker(p, m); err == nil {
			t.Errorf("%s was rewritten", name)
		}
		if raw, _ := os.ReadFile(p); string(raw) != body {
			t.Errorf("%s changed to %s", name, raw)
		}
	}
	empty := filepath.Join(dir, "empty.json")
	os.WriteFile(empty, nil, 0o644)
	if changed, err := PointDocker(empty, m); err != nil || !changed {
		t.Errorf("an empty file: %v %v", changed, err)
	}
}

func static(key, session string) aws.CredentialsProvider {
	return aws.CredentialsProviderFunc(func(context.Context) (aws.Credentials, error) {
		return aws.Credentials{AccessKeyID: key, SecretAccessKey: "secret", SessionToken: session}, nil
	})
}
