package registry

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	v4 "github.com/aws/aws-sdk-go-v2/aws/signer/v4"
)

// ECRToken is the Source that calls ECR's GetAuthorizationToken in region with cfg's credentials (on a machine, the
// instance role's), at api (https://api.ecr.<region>.amazonaws.com when empty). It is one signed JSON call, so the
// daemon takes no ECR client module for it.
func ECRToken(cfg aws.Config, region, api string, hc *http.Client) Source {
	if api == "" {
		api = "https://api.ecr." + region + ".amazonaws.com"
	}
	signer := v4.NewSigner()
	return func(ctx context.Context) (Token, error) {
		creds, err := cfg.Credentials.Retrieve(ctx)
		if err != nil {
			return Token{}, fmt.Errorf("credentials: %w", err)
		}
		body := []byte("{}")
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, api+"/", bytes.NewReader(body))
		if err != nil {
			return Token{}, err
		}
		req.Header.Set("Content-Type", "application/x-amz-json-1.1")
		req.Header.Set("X-Amz-Target", "AmazonEC2ContainerRegistry_V20150921.GetAuthorizationToken")
		sum := sha256.Sum256(body)
		if err := signer.SignHTTP(ctx, creds, req, hex.EncodeToString(sum[:]), "ecr", region, time.Now()); err != nil {
			return Token{}, err
		}
		resp, err := hc.Do(req)
		if err != nil {
			return Token{}, err
		}
		defer resp.Body.Close()
		raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
		if err != nil {
			return Token{}, err
		}
		if resp.StatusCode != http.StatusOK {
			var e struct {
				Type    string `json:"__type"`
				Message string `json:"message"`
			}
			json.Unmarshal(raw, &e)
			return Token{}, fmt.Errorf("GetAuthorizationToken answered %d %s %s", resp.StatusCode, e.Type, e.Message)
		}
		var out struct {
			AuthorizationData []struct {
				AuthorizationToken string  `json:"authorizationToken"`
				ExpiresAt          float64 `json:"expiresAt"`
				ProxyEndpoint      string  `json:"proxyEndpoint"`
			} `json:"authorizationData"`
		}
		if err := json.Unmarshal(raw, &out); err != nil {
			return Token{}, fmt.Errorf("GetAuthorizationToken: %w", err)
		}
		if len(out.AuthorizationData) != 1 {
			return Token{}, fmt.Errorf("GetAuthorizationToken answered %d tokens", len(out.AuthorizationData))
		}
		d := out.AuthorizationData[0]
		sec, frac := math.Modf(d.ExpiresAt)
		return Token{Auth: d.AuthorizationToken, Endpoint: d.ProxyEndpoint, Expires: time.Unix(int64(sec), int64(frac*1e9))}, nil
	}
}
