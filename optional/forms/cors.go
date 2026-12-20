package main

import (
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
)

func origin(raw string) string {
	u, e := url.Parse(raw)
	if e != nil || u.User != nil || u.Hostname() == "" || u.Path != "" || strings.ContainsAny(raw, "?#,") || strings.HasSuffix(raw, ":") || (u.Scheme != "https" && u.Scheme != "http") {
		return ""
	}
	p := u.Port()
	if p == "" {
		p = map[string]string{"https": "443", "http": "80"}[u.Scheme]
	}
	n, e := strconv.Atoi(p)
	if e != nil || n < 1 || n > 65535 {
		return ""
	}
	return u.Scheme + "://" + net.JoinHostPort(strings.ToLower(u.Hostname()), strconv.Itoa(n))
}
func one(h http.Header, k string) string {
	if len(h.Values(k)) != 1 {
		return ""
	}
	return h.Get(k)
}
func cors(h http.Header, r *http.Request, f *Form, method string) int {
	h.Add("Vary", "Origin")
	o := one(r.Header, "Origin")
	if len(r.Header.Values("Origin")) > 0 {
		allowed := false
		for _, a := range f.Security.Origins {
			if origin(o) == origin(a) {
				allowed = true
			}
		}
		if !allowed {
			return 403
		}
		h.Set("Access-Control-Allow-Origin", o)
		h.Set("Access-Control-Expose-Headers", "Retry-After")
	}
	if r.Method != method && r.Method != "OPTIONS" {
		return 405
	}
	if o == "" && r.Method != "GET" {
		return 403
	}
	if r.Method != "OPTIONS" {
		return 0
	}
	if one(r.Header, "Access-Control-Request-Method") != method {
		return 403
	}
	for _, line := range r.Header.Values("Access-Control-Request-Headers") {
		for _, k := range strings.Split(line, ",") {
			switch http.CanonicalHeaderKey(strings.TrimSpace(k)) {
			case "Authorization", "Content-Type", "Idempotency-Key":
			default:
				return 403
			}
		}
	}
	h.Set("Access-Control-Allow-Headers", "Authorization, Content-Type, Idempotency-Key")
	h.Set("Access-Control-Allow-Methods", method)
	return 204
}
