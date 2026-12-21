package main

import (
	"context"
	"crypto/tls"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/textproto"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestNormalizeAddress(t *testing.T) {
	for _, input := range []string{"contact@例え.jp", "contact@XN--R8JZ45G.JP"} {
		address, ok := normalizeAddress(input)
		if !ok || address != "contact@xn--r8jz45g.jp" {
			t.Errorf("normalizeAddress(%q) = %q, %v", input, address, ok)
		}
	}
	for _, input := range []string{"Sender <contact@example.com>", "contact@example.com.", "contact@example.com\n"} {
		if _, ok := normalizeAddress(input); ok {
			t.Errorf("normalizeAddress accepted %q", input)
		}
	}
}

func TestQuotedDisplayFrom(t *testing.T) {
	const address = `"Forms @ desk"@EXAMPLE.COM`
	normalized, ok := normalizeSender(address)
	if !ok || normalized != "Forms @ desk@example.com" {
		t.Fatalf("quoted From = %q, %v", normalized, ok)
	}
	for _, input := range []string{`"Person" <forms@example.com>`, `"desk"@example.com (comment)`, `"desk"@example.com, another@example.com`} {
		if _, ok := normalizeSender(input); ok {
			t.Errorf("accepted non-bare From %q", input)
		}
	}
	cfg, server, _ := fixture(t)
	cfg = strings.Replace(cfg, "      envelope_from:", "      from: '"+address+"'\n      envelope_from:", 1)
	s := start(t, cfg, server)
	message, err := s.Forms[0].render(map[string]string{"email": "guest@example.net", "message": "fixture"})
	if err != nil || !strings.Contains(string(message), `<"Forms @ desk"@example.com>`) {
		t.Fatalf("expected a quoted From header, got %v\n%s", err, message)
	}
}

func TestSenderGate(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) == 1 {
			w.WriteHeader(503)
			return
		}
		switch r.URL.Path {
		case "/internal/workload-submission/domains":
			fmt.Fprint(w, `["EXAMPLE.com"]`)
		case "/internal/forms/mailbox":
			fmt.Fprint(w, r.URL.Query().Get("address") == "bounce@example.com")
		default:
			t.Error("unexpected Admin route")
		}
	}))
	defer server.Close()
	f := &Form{Mail: Mail{From: "any@example.com", Envelope: "bounce@example.com"}}
	if f.checkSender(server.URL) || f.ready.Load() {
		t.Fatal("transient failure")
	}
	if !f.checkSender(server.URL) || !f.ready.Load() {
		t.Fatal("recovery")
	}
	for _, m := range []Mail{{From: "any@sub.example.com", Envelope: "bounce@example.com"}, {From: "any@example.com", Envelope: "missing@example.com"}} {
		fresh := &Form{Mail: m}
		if !fresh.checkSender(server.URL) || fresh.ready.Load() {
			t.Error("negative result")
		}
	}
}

func TestSMTP(t *testing.T) {
	cfg, server, _ := fixture(t)
	for _, tc := range []struct {
		name, final string
		want        outcome
		data        bool
	}{
		{"missing STARTTLS", "", rejected, false}, {"wrong name", "", rejected, false}, {"missing certificate", "", rejected, false},
		{"second RCPT fails", "", rejected, false}, {"lost reply", "", uncertain, true}, {"deferred", "451 deferred", rejected, true},
		{"permanent", "550 rejected", rejected, true}, {"queued", "250 queued", accepted, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := start(t, cfg, server)
			s.tls.ServerName = "example.com"
			if tc.name == "wrong name" {
				s.tls.ServerName = "wrong.example"
			}
			if tc.name == "missing certificate" {
				s.tls.Certificates = nil
			}
			listener, e := net.Listen("tcp", "127.0.0.1:0")
			if e != nil {
				t.Fatal(e)
			}
			defer listener.Close()
			seen := make(chan bool, 1)
			go func() {
				data := false
				defer func() { seen <- data }()
				conn, e := listener.Accept()
				if e != nil {
					return
				}
				defer conn.Close()
				conn.SetDeadline(time.Now().Add(6 * time.Second))
				p := textproto.NewConn(conn)
				p.PrintfLine("220 test")
				recipients := 0
				for {
					line, e := p.ReadLine()
					if e != nil {
						return
					}
					switch strings.Fields(line)[0] {
					case "EHLO":
						if tc.name == "missing STARTTLS" {
							p.PrintfLine("250 test")
						} else {
							p.PrintfLine("250-test\r\n250 STARTTLS")
						}
					case "STARTTLS":
						p.PrintfLine("220 ready")
						secure := tls.Server(conn, &tls.Config{Certificates: server.TLS.Certificates, ClientAuth: tls.RequireAnyClientCert})
						if secure.Handshake() != nil {
							return
						}
						p = textproto.NewConn(secure)
					case "MAIL":
						p.PrintfLine("250 ok")
					case "RCPT":
						recipients++
						if tc.name == "second RCPT fails" && recipients == 2 {
							p.PrintfLine("550 unknown")
						} else {
							p.PrintfLine("250 ok")
						}
					case "DATA":
						data = true
						if recipients != 2 {
							t.Error("not all recipients checked")
						}
						p.PrintfLine("354 send")
						if _, e := p.ReadDotBytes(); e != nil {
							t.Error(e)
						}
						if tc.final != "" {
							p.PrintfLine("%s", tc.final)
						}
						return
					default:
						t.Error("unexpected SMTP command")
						return
					}
				}
			}()
			conn, e := net.Dial("tcp", listener.Addr().String())
			if e != nil {
				t.Fatal(e)
			}
			ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
			defer cancel()
			got := s.transaction(ctx, conn, &Mail{Envelope: "b@example.com", Recipients: []string{"x@example.com", "y@example.com"}}, []byte("Subject: test\r\n\r\nhello"))
			if data := <-seen; got != tc.want || data != tc.data {
				t.Errorf("outcome %v, DATA %v", got, data)
			}
		})
	}
}
