package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/tls"
	"encoding/json"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"net/netip"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"unicode/utf8"

	playground "github.com/go-playground/validator/v10"
	"github.com/redis/go-redis/v9"
)

var version = "dev"

type Service struct {
	*Config
	submissionEnabled bool
	db                *redis.Client
	issuer            *http.Client
	tls               *tls.Config
	routes            map[string]*Form
	slots             map[string]chan struct{}
	patterns          map[string]*regexp.Regexp
	validator         *playground.Validate
	deliver           func(context.Context, *Mail, []byte) outcome
}

var counts [600]atomic.Uint64

type schema struct {
	Status      string                    `json:"status"`
	Version     string                    `json:"version"`
	ContextPath string                    `json:"contextPath"`
	APIBasePath string                    `json:"apiBasePath"`
	Fields      []FieldConfig             `json:"fields"`
	Validation  map[string]ValidationRule `json:"validation"`
}

type result struct {
	code    int
	body    any
	retry   int
	outcome string
}

func status(code int) result     { return result{code: code} }
func limited(seconds int) result { return result{code: 429, retry: seconds} }
func (s *Service) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	id := rand.Text()
	w.Header().Set("X-Request-ID", id)
	res := status(500)
	defer func() {
		if recover() != nil {
			res = status(500)
		}
		counts[res.code].Add(1)
		slog.Info("forms", "request_id", id, "status", res.code, "outcome", value(res.outcome, http.StatusText(res.code)))
		if res.retry > 0 {
			w.Header().Set("Retry-After", strconv.Itoa(res.retry))
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(res.code)
		if res.code == 204 {
			return
		}
		if res.body == nil {
			name := strings.ReplaceAll(http.StatusText(res.code), " ", "")
			if res.code == 413 {
				name = "PayloadTooLarge"
			}
			res.body = map[string]string{"status": name}
			if res.code == 200 {
				res.body = map[string]string{"status": "Ok", "version": version}
			}
		}
		json.NewEncoder(w).Encode(res.body)
	}()
	res = s.handle(w, r)
}

var bearer = regexp.MustCompile(`(?i)^Bearer +([A-Za-z0-9._~+/-]+=*)$`)
var keyRE = regexp.MustCompile(`^[!-~]{1,200}$`)

func (s *Service) handle(w http.ResponseWriter, r *http.Request) result {
	if s == nil {
		return status(503)
	}
	f := s.routes[r.URL.Path]
	if f == nil || r.URL.EscapedPath() != r.URL.Path {
		return status(404)
	}
	op := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
	method := "POST"
	if op == "schema" {
		method = "GET"
	}
	if code := cors(w.Header(), r, f, method); code != 0 {
		return status(code)
	}
	if method == "GET" {
		api := strings.TrimSuffix(r.URL.Path, "/schema")
		return result{code: 200, body: schema{
			Status: "Ok", Version: version, ContextPath: strings.TrimSuffix(api, "/api/v1"),
			APIBasePath: api, Fields: f.Form.Fields, Validation: f.public,
		}}
	}
	send := op == "sendmail"
	if send && !s.submissionEnabled {
		return result{code: 503, outcome: "submission_disabled"}
	}
	if send && s.tls.ServerName == "" {
		return result{code: 503, outcome: "smtp_host_invalid"}
	}
	if send && !f.ready.Load() {
		return result{code: 503, outcome: "sender_unverified"}
	}
	if r.ContentLength > s.Limits.Body {
		return status(413)
	}
	b, e := io.ReadAll(io.LimitReader(r.Body, s.Limits.Body+1))
	if int64(len(b)) > s.Limits.Body {
		return status(413)
	}
	if e != nil {
		return status(400)
	}
	mt, _, e := mime.ParseMediaType(one(r.Header, "Content-Type"))
	if e != nil || mt != "application/json" {
		return status(415)
	}
	token := bearer.FindStringSubmatch(one(r.Header, "Authorization"))
	if token == nil {
		return status(401)
	}
	key := ""
	if len(r.Header.Values("Idempotency-Key")) > 0 {
		key = one(r.Header, "Idempotency-Key")
		if !keyRE.MatchString(key) {
			return status(400)
		}
	}
	ip, e := netip.ParseAddr(one(r.Header, "X-Real-IP"))
	if e != nil || ip.Zone() != "" {
		return status(503)
	}
	ip = ip.Unmap()
	if ip.Is6() {
		ip = netip.PrefixFrom(ip, 64).Masked().Addr()
	}
	bucket := f.ID + ":" + op + ":" + ip.String()
	ctx := r.Context()
	rate := f.Security.Rate
	if res := s.limit(ctx, []string{"req:" + bucket, "fail:" + bucket}, 60, rate.Requests, rate.Failures, 1, 0); res.code != 0 {
		return res
	}
	select {
	case s.slots[op] <- struct{}{}:
		defer func() { <-s.slots[op] }()
	default:
		return limited(1)
	}
	res := status(s.authorize(ctx, f, op, token[1]))
	var values map[string]string
	if res.code == 200 {
		obj := object(b)
		if obj == nil {
			res = status(400)
		} else {
			var errs map[string]FieldError
			values, errs = s.validate(f, obj)
			if len(errs) > 0 {
				res = result{code: 400, body: map[string]any{"status": "BadRequest", "errors": errs}}
			}
		}
	}
	if res.code == 400 || res.code == 401 || res.code == 403 {
		if fail := s.limit(context.WithoutCancel(ctx), []string{"fail:" + bucket}, 60, 0, 0, 1, 0); fail.code != 0 {
			return fail
		}
	}
	if res.code == 200 && send {
		return s.submit(f, key, values)
	}
	return res
}

// Reject duplicate top-level keys, including duplicate authorization claims.
func object(b []byte) map[string]any {
	if !utf8.Valid(b) {
		return nil
	}
	d := json.NewDecoder(bytes.NewReader(b))
	t, e := d.Token()
	if e != nil || t != json.Delim('{') {
		return nil
	}
	obj := map[string]any{}
	for d.More() {
		k, e := d.Token()
		if e != nil {
			return nil
		}
		name, ok := k.(string)
		if !ok {
			return nil
		}
		if _, ok := obj[name]; ok {
			return nil
		}
		var v any
		if d.Decode(&v) != nil {
			return nil
		}
		obj[name] = v
	}
	if t, e = d.Token(); e != nil || t != json.Delim('}') || d.Decode(new(any)) != io.EOF {
		return nil
	}
	return obj
}
