package main

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

const socket = "/run/forms/forms.sock"

func local() {
	os.Remove(socket)
	l, e := net.Listen("unix", socket)
	if e != nil {
		os.Exit(1)
	}
	os.Chmod(socket, 0600)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) { fmt.Fprintln(w, "ok") })
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, r *http.Request) {
		for code := range counts {
			if n := counts[code].Load(); n > 0 {
				fmt.Fprintf(w, "forms_requests_total{status=%q} %d\n", fmt.Sprint(code), n)
			}
		}
	})
	if http.Serve(l, mux) != nil {
		os.Exit(1)
	}
}
func main() {
	if len(os.Args) > 1 {
		c := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return new(net.Dialer).DialContext(ctx, "unix", socket)
		}}}
		r, e := c.Get("http://local/" + os.Args[1])
		if e != nil || r.StatusCode != 200 {
			os.Exit(1)
		}
		io.Copy(os.Stdout, r.Body)
		return
	}
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stdout, nil)))
	go local()
	var h http.Handler = http.NotFoundHandler()
	if strings.EqualFold(os.Getenv("FORMS_ENABLED"), "true") {
		b, _ := os.ReadFile("/config/forms.yaml")
		s, e := load(b, os.Getenv("WEB_BASE_PATH")+value(os.Getenv("WEB_FORMS"), "/forms"), value(os.Getenv("FORMS_SMTP_HOST"), "workload-smtp"))
		h = s
		if e != nil {
			slog.Error("invalid forms configuration")
		} else {
			s.deliver = s.smtp
			if s.submissionEnabled {
				if s.tls.ServerName == "" {
					slog.Error("invalid forms SMTP hostname")
				} else {
					s.checkSenders()
				}
			}
		}
	}
	server := http.Server{Handler: h, Addr: value(os.Getenv("FORMS_BIND"), "127.0.0.1") + ":18080", ReadTimeout: 15 * time.Second, IdleTimeout: 60 * time.Second, MaxHeaderBytes: 32768}
	if server.ListenAndServe() != nil {
		os.Exit(1)
	}
}

func (s *Service) checkSenders() {
	admin := value(os.Getenv("FORMS_ADMIN_URL"), "http://admin:8080")
	for _, f := range s.Forms {
		go func() {
			for !f.checkSender(admin) {
				time.Sleep(5 * time.Second)
			}
		}()
	}
}
