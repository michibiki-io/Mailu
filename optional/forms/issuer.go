package main

import (
	"context"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

func httpClient(timeout time.Duration) *http.Client {
	return &http.Client{Timeout: timeout, Transport: &http.Transport{DisableKeepAlives: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}
func (s *Service) authorize(ctx context.Context, f *Form, op, token string) int {
	a := s.Introspection
	c := a.Clients[f.Authorization[op].Client]
	req, e := http.NewRequestWithContext(ctx, "POST", a.Endpoint, strings.NewReader(url.Values{"token": {token}}.Encode()))
	if e != nil {
		return 503
	}
	req.SetBasicAuth(url.QueryEscape(c.ID), url.QueryEscape(c.secret))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, e := s.issuer.Do(req)
	if e != nil {
		return 503
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return 503
	}
	b, e := io.ReadAll(io.LimitReader(resp.Body, 65537))
	if e != nil || len(b) > 65536 {
		return 503
	}
	obj := object(b)
	active, ok := obj["active"].(bool)
	if !ok {
		return 503
	}
	if !active {
		return 401
	}
	if v, present := obj["exp"]; present {
		exp, ok := v.(float64)
		if !ok {
			return 503
		}
		if exp <= float64(time.Now().Unix()) {
			return 401
		}
	}
	aud := obj["aud"]
	if arr, ok := aud.([]any); ok && len(arr) == 1 {
		aud = arr[0]
	}
	if aud != c.Audience {
		return 403
	}
	single, ok := obj["single_use"].(bool)
	if !ok {
		return 503
	}
	if single != (op == "sendmail") {
		return 403
	}
	return 200
}
