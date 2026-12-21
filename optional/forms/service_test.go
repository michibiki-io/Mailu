package main

import (
	"context"
	"crypto/x509"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const api = "/nested/mail/forms/contact/api/v1/"
const good = `{"email":"person@example.org","message":"<b>hello</b>"}`
const allowed = "https://www.example.com:443"

func fixture(t *testing.T) (string, *httptest.Server, *atomic.Int32) {
	t.Helper()
	t.Setenv("DOMAIN", "example.com")
	var calls atomic.Int32
	var used sync.Map
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		id, pw, ok := r.BasicAuth()
		if !ok || pw != "test-"+id || r.Method != "POST" {
			t.Error("bad client authentication")
		}
		token := r.FormValue("token")
		switch token {
		case "wrong":
			fmt.Fprint(w, `{"active":true,"aud":"wrong","single_use":false}`)
			return
		case "expired":
			fmt.Fprint(w, `{"active":true,"exp":1}`)
			return
		case "missing":
			fmt.Fprint(w, `{"active":true,"aud":"contact-validate"}`)
			return
		case "redirect":
			http.Redirect(w, r, "/again", 307)
			return
		}
		active := strings.HasPrefix(token, id)
		if active && id == "sendmail" {
			_, loaded := used.LoadOrStore(token, true)
			active = !loaded
		}
		fmt.Fprintf(w, `{"active":%t,"aud":["contact-%s"],"single_use":%t,"sub":"%s"}`, active, id, id == "sendmail", token)
	}))
	t.Cleanup(server.Close)
	dir := t.TempDir()
	cert := server.TLS.Certificates[0]
	key, e := x509.MarshalPKCS8PrivateKey(cert.PrivateKey)
	if e != nil {
		t.Fatal(e)
	}
	crt := string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert.Certificate[0]}))
	for name, v := range map[string]string{"store": value(os.Getenv("TEST_REDIS"), "redis://127.0.0.1:1"), "validate": "test-validate", "sendmail": "test-sendmail", "smtp-ca": crt, "forms-cert": crt, "forms-key": string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: key}))} {
		if e := os.WriteFile(dir+"/"+name, []byte(v), 0600); e != nil {
			t.Fatal(e)
		}
	}
	b, e := os.ReadFile("examples/forms.yaml")
	if e != nil {
		t.Fatal(e)
	}
	return strings.NewReplacer("/run/secrets", dir, "https://auth.example.com", server.URL).Replace(string(b)), server, &calls
}
func start(t *testing.T, cfg string, server *httptest.Server) *Service {
	t.Helper()
	s, e := load([]byte(cfg), "/nested/mail/forms", "smtp")
	if e != nil {
		t.Fatal(e)
	}
	s.issuer.Transport = server.Client().Transport
	s.Forms[0].ready.Store(true)
	t.Cleanup(func() { s.db.Close() })
	return s
}
func call(s *Service, op, token, body, key, ip string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", api+op, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json; charset=UTF-8")
	r.Header.Set("Authorization", "Bearer "+token)
	r.Header.Set("Origin", allowed)
	r.Header.Set("X-Real-IP", ip)
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	s.ServeHTTP(w, r)
	return w
}
func TestConfig(t *testing.T) {
	cfg, server, _ := fixture(t)
	addresses := strings.NewReplacer("bounces@example.com", `'"Bounces"@EXAMPLE.COM'`, "sales@example.com", "Sales@EXAMPLE.COM")
	s := start(t, addresses.Replace(cfg), server)
	for _, form := range s.Forms {
		if form.Mail.Envelope != "bounces@example.com" || form.Mail.Recipients[0] != "sales@example.com" {
			t.Fatalf("expected canonical local mailboxes, got %q and %v", form.Mail.Envelope, form.Mail.Recipients)
		}
	}
	for _, pair := range [][2]string{{"600", "30"}, {"client: submission", "client: validation"}, {"contact-sendmail", "contact-validate"}, {"client_id: sendmail", "client_id: validate"}, {"forms-key", "smtp-ca"}, {"email, label", "fields, label"}, {"message, label", "email, label"}, {"recipients:", "bad:"}, {"[sales@example.com]", "[sales@example.com, sales@example.com]"}, {"[required, length]", "[missing]"}, {"tag: max=4000", "pattern: '['"}, {"https://127", "http://127"}, {"subject: Web お問い合わせ", "subject: \"a\\nb\""}, {"submissions_per_hour: 20", "submissions_per_hour: 0"}} {
		if _, e := load([]byte(strings.Replace(cfg, pair[0], pair[1], 1)), "/forms", "smtp"); e == nil {
			t.Errorf("accepted %v", pair)
		}
	}
}

func TestExplicitMailTemplate(t *testing.T) {
	cfg, server, _ := fixture(t)
	t.Chdir(t.TempDir())
	cfg = strings.Replace(cfg, "      envelope_from:", "      template_path: default_mail_template.html\n      envelope_from:", 1)
	if s, err := load([]byte(cfg), "/forms", "smtp"); s != nil || err == nil {
		t.Fatal("accepted missing explicit mail template")
	}
	if err := os.WriteFile("default_mail_template.html", []byte("<p>Operator template {{ message }}</p>"), 0600); err != nil {
		t.Fatal(err)
	}
	s := start(t, cfg, server)
	message, err := s.Forms[0].render(map[string]string{"message": "<fixture>"})
	if err != nil || !strings.Contains(string(message), "Operator template &lt;fixture&gt;") {
		t.Fatalf("explicit template was not rendered: %v", err)
	}
}

func TestCiliumSubmissionTLS(t *testing.T) {
	cfg, _, _ := fixture(t)
	t.Setenv("WORKLOAD_SUBMISSION_MODE", "cilium")
	var lines []string
	for _, line := range strings.Split(cfg, "\n") {
		setting := strings.TrimSpace(line)
		if !strings.HasPrefix(setting, "cert_file:") && !strings.HasPrefix(setting, "key_file:") {
			lines = append(lines, line)
		}
	}
	withoutClient := strings.Join(lines, "\n")
	s, err := load([]byte(withoutClient), "/forms", "workload-smtp")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.db.Close() })
	if s.tls.ServerName != "workload-smtp" || s.tls.RootCAs == nil || len(s.tls.Certificates) != 0 {
		t.Fatal("Cilium mode must verify the server without presenting a client certificate")
	}
	if _, err := load([]byte(cfg), "/forms", "workload-smtp"); err == nil {
		t.Error("Cilium mode accepted a client certificate")
	}
	if _, err := load([]byte(withoutClient), "/forms", "smtp"); err == nil {
		t.Error("Cilium mode accepted the Compose SMTP hostname")
	}
}

func TestSMTPPEMFiles(t *testing.T) {
	for _, file := range []struct{ setting, name, label string }{
		{"ca_file:", "smtp-ca", "CERTIFICATE"},
		{"cert_file:", "forms-cert", "CERTIFICATE"},
		{"key_file:", "forms-key", "PRIVATE KEY"},
	} {
		t.Run(file.name, func(t *testing.T) {
			cfg, server, _ := fixture(t)
			var path string
			for _, line := range strings.Split(cfg, "\n") {
				if value, ok := strings.CutPrefix(strings.TrimSpace(line), file.setting); ok {
					path = strings.TrimSpace(value)
					break
				}
			}
			valid, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			malformed := pem.EncodeToMemory(&pem.Block{Type: file.label, Bytes: []byte("invalid DER")})
			contentsList := []string{string(valid) + string(malformed), string(malformed) + string(valid),
				" " + string(valid), string(valid) + "\t" + string(valid), "\n \t\r\n"}
			for _, contents := range contentsList {
				if err := os.WriteFile(path, []byte(contents), 0600); err != nil {
					t.Fatal(err)
				}
				s, err := load([]byte(cfg), "/nested/mail/forms", "smtp")
				if s != nil || err == nil {
					t.Fatal("accepted a partly malformed SMTP PEM file")
				}
				response := httptest.NewRecorder()
				s.ServeHTTP(response, httptest.NewRequest("GET", api+"schema", nil))
				if response.Code != 503 {
					t.Fatalf("schema returned %d, want 503", response.Code)
				}
			}
			if file.label == "CERTIFICATE" {
				valid = []byte(string(valid) + " \t\r\n" + string(valid))
			}
			if err := os.WriteFile(path, valid, 0600); err != nil {
				t.Fatal(err)
			}
			start(t, cfg, server)
		})
	}
}
func TestHTTP(t *testing.T) {
	cfg, server, calls := fixture(t)
	s := start(t, cfg, server)
	for _, tc := range []struct {
		method, op, origin, media, auth, body, key, preflight string
		code                                                  int
	}{
		{"GET", "schema", "", "", "", "", "", "", 200},
		{"GET", "schema", "https://bad.example", "", "", "", "", "", 403},
		{"GET", "schema/", allowed, "", "", "", "", "", 404},
		{"GET", "%73chema", allowed, "", "", "", "", "", 404},
		{"PUT", "sendmail", allowed, "", "", "", "", "", 405},
		{"OPTIONS", "validate", allowed, "", "", "", "", "POST", 204},
		{"OPTIONS", "schema", allowed, "", "", "", "", "POST", 403},
		{"OPTIONS", "sendmail", "", "", "", "", "", "POST", 403},
		{"POST", "sendmail", "", "", "", "", "", "", 403},
		{"POST", "validate", allowed, "", "", strings.Repeat("x", 65537), "", "", 413},
		{"POST", "sendmail", allowed, "text/plain", "", "", "", "", 415},
		{"POST", "validate", allowed, "application/json", "bad", "{", "", "", 401},
		{"POST", "sendmail", allowed, "application/json", "Bearer a", "{", "bad key", "", 400},
		{"POST", "sendmail", allowed, "application/json", "duplicate", "{", "", "", 401},
	} {
		r := httptest.NewRequest(tc.method, api+tc.op, strings.NewReader(tc.body))
		for k, v := range map[string]string{"Origin": tc.origin, "Authorization": tc.auth, "Content-Type": tc.media, "Idempotency-Key": tc.key, "Access-Control-Request-Method": tc.preflight} {
			if v != "" {
				r.Header.Set(k, v)
			}
		}
		if tc.auth == "duplicate" {
			r.Header["Authorization"] = []string{"Bearer a", "Bearer b"}
		}
		w := httptest.NewRecorder()
		s.ServeHTTP(w, r)
		if w.Code != tc.code {
			t.Errorf("%s %s got %d want %d", tc.method, tc.op, w.Code, tc.code)
		}
		if tc.origin == allowed && tc.code != 404 && (w.Header().Get("Access-Control-Allow-Origin") != allowed || w.Header().Get("Access-Control-Expose-Headers") != "Retry-After") {
			t.Error("CORS")
		}
		if tc.code == 200 && (!strings.Contains(w.Body.String(), strings.TrimSuffix(api, "/")) || strings.Contains(w.Body.String(), "sales@")) {
			t.Error("schema")
		}
	}
	if calls.Load() != 0 {
		t.Error("early introspection")
	}
}
func TestSharedState(t *testing.T) {
	if os.Getenv("TEST_REDIS") == "" {
		t.Skip("use tests/forms/unit.sh")
	}
	cfg, server, calls := fixture(t)
	s := start(t, cfg, server)
	for _, op := range []string{"validate", "sendmail"} {
		w := call(s, op, op, good, "invalid key", "192.0.2.1")
		if w.Code != 400 || calls.Load() != 0 {
			t.Fatalf("%s checked the invalid key too late: status=%d, issuer calls=%d", op, w.Code, calls.Load())
		}
	}
	var attempts atomic.Int32
	deliver := func(ctx context.Context, m *Mail, b []byte) outcome {
		if strings.Contains(string(b), "<b>hello") || !strings.Contains(string(b), "forms@example.com") {
			t.Error("unsafe message")
		}
		attempts.Add(1)
		return accepted
	}
	s.deliver = deliver
	post := func(s *Service, op, token, body, key string, want int) string {
		t.Helper()
		w := call(s, op, token, body, key, "192.0.2.1")
		if w.Code != want {
			t.Errorf("%s got %d want %d", token, w.Code, want)
		}
		return w.Body.String()
	}
	for token, code := range map[string]int{"expired": 401, "invalid": 401, "wrong": 403, "redirect": 503, "missing": 503, "sendmail1": 401} {
		post(s, "validate", token, "{", "", code)
	}
	a := post(s, "validate", "validate", "{}", "", 400)
	if b := post(s, "sendmail", "sendmail1", "{}", "", 400); a != b || !strings.Contains(a, "validation_required") {
		t.Error("field errors")
	}
	post(s, "sendmail", "sendmail1", good, "", 401)
	post(s, "sendmail", "sendmail2", good, "one", 200)
	other := start(t, cfg, server)
	other.deliver = deliver
	post(other, "sendmail", "sendmail3", good, "one", 200)
	post(other, "sendmail", "sendmail4", strings.Replace(good, "hello", "new", 1), "one", 409)
	if attempts.Load() != 1 {
		t.Fatal("duplicate")
	}
	for i, test := range []struct {
		out  outcome
		want int
	}{{uncertain, 409}, {rejected, 200}} {
		s.deliver = func(context.Context, *Mail, []byte) outcome { return test.out }
		k := fmt.Sprint(i)
		post(s, "sendmail", "sendmail-a"+k, good, k, 503)
		post(other, "sendmail", "sendmail-b"+k, good, k, test.want)
	}
	var wg sync.WaitGroup
	for i := range 4 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			w := call(other, "sendmail", "sendmail-once", good, fmt.Sprintf("p%d", i), "192.0.2.2")
			if w.Code != 401 && w.Code != 200 {
				t.Error(w.Code)
			}
		}()
	}
	wg.Wait()
	if attempts.Load() != 3 {
		t.Error("single use")
	}
	for _, service := range []*Service{s, other} {
		service.Forms[0].Security.Rate.Requests = 2
		service.Forms[0].Security.Rate.Failures = 1
	}
	call(s, "validate", "validate", good, "", "2001:db8::1")
	call(other, "validate", "validate", good, "", "2001:db8::2")
	call(s, "validate", "validate", "{}", "", "192.0.2.10")
	before := calls.Load()
	for _, ip := range []string{"2001:db8::3", "192.0.2.10"} {
		if w := call(other, "validate", "validate", good, "", ip); w.Code != 429 || w.Header().Get("Retry-After") == "" {
			t.Error("minute limit", w.Code)
		}
	}
	if calls.Load() != before {
		t.Error("late limit")
	}
	if w := call(other, "validate", "validate", good, "", "2001:db8:0:1::1"); w.Code != 200 {
		t.Error("wrong bucket")
	}
	for _, srv := range []*Service{s, other} {
		srv.Forms[0].Mail.Recipients = []string{"a@example.com", "b@example.com"}
		srv.Forms[0].Security.Rate.Hour = 7
		srv.deliver = deliver
	}
	if w := call(s, "sendmail", "sendmail-q1", good, "quota1", "192.0.2.11"); w.Code != 200 {
		t.Error(w.Code)
	}
	if w := call(other, "sendmail", "sendmail-q2", good, "quota2", "192.0.2.11"); w.Code != 429 {
		t.Error(w.Code)
	}
	other.db.Close()
	if w := call(other, "validate", "validate", good, "", "192.0.2.12"); w.Code != 503 {
		t.Error("storage unavailable")
	}
}

func TestConcurrencyAndReservation(t *testing.T) {
	if os.Getenv("TEST_REDIS") == "" {
		t.Skip("use tests/forms/unit.sh")
	}
	cfg, server, calls := fixture(t)
	cfg = strings.Replace(cfg, "id: contact", "id: contention", 1)
	a, b := start(t, cfg, server), start(t, cfg, server)
	a.slots["validate"] = make(chan struct{}, 1)
	a.slots["validate"] <- struct{}{}
	if w := call(a, "validate", "validate", good, "", "192.0.2.99"); w.Code != 429 || w.Header().Get("Retry-After") != "1" || calls.Load() != 0 {
		t.Fatal("slot did not reject early")
	}
	entered, release := make(chan struct{}), make(chan struct{})
	a.deliver = func(context.Context, *Mail, []byte) outcome { close(entered); <-release; return accepted }
	b.deliver = func(context.Context, *Mail, []byte) outcome { t.Error("second delivery"); return rejected }
	result := make(chan int, 1)
	go func() { result <- call(a, "sendmail", "sendmail-first", good, "same", "192.0.2.99").Code }()
	select {
	case <-entered:
	case code := <-result:
		t.Fatalf("unexpected early response %d", code)
	case <-time.After(5 * time.Second):
		t.Fatal("delivery timeout")
	}
	w := call(b, "sendmail", "sendmail-next", good, "same", "192.0.2.99")
	close(release)
	if <-result != 200 || w.Code != 409 {
		t.Fatal("reservation not exclusive")
	}
	// The same key on another form must be independent.
	b.Forms[0].ID = "different"
	b.deliver = func(context.Context, *Mail, []byte) outcome { return rejected }
	if w := call(b, "sendmail", "sendmail-other", good, "same", "192.0.2.99"); w.Code != 503 {
		t.Error(w.Code)
	}
}

func TestSubmissionReservesTimeToReleaseKey(t *testing.T) {
	if os.Getenv("TEST_REDIS") == "" {
		t.Skip("use tests/forms/unit.sh")
	}
	cfg, issuer, _ := fixture(t)
	s := start(t, cfg, issuer)
	started := time.Now()
	s.deliver = func(ctx context.Context, _ *Mail, _ []byte) outcome {
		deadline, ok := ctx.Deadline()
		if !ok || !deadline.Before(started.Add(29*time.Second)) {
			t.Error("SMTP uses the reservation's remaining Redis update time")
		}
		return rejected
	}
	values := map[string]string{"email": "fixture@example.org", "message": "configuration test"}
	if got := s.submit(s.Forms[0], "release-budget", values); got.code != 503 {
		t.Fatalf("first submission = %d", got.code)
	}
	s.deliver = func(context.Context, *Mail, []byte) outcome { return accepted }
	if got := s.submit(s.Forms[0], "release-budget", values); got.code != 200 {
		t.Fatalf("retry after definitive failure = %d", got.code)
	}
}

func TestRulesAndDefaults(t *testing.T) {
	cfg, server, _ := fixture(t)
	cfg = strings.Replace(cfg, "validation:\n  required:", `validation:
  phone: {tag: jp_phone, code: phone, message: phone}
  choice: {tag: oneof=one two, code: choice, message: choice}
  zip: {pattern: '^[0-9]{3}$', code: zip, message: zip}
  required:`, 1)
	cfg += `        - {name: phone, label: Phone, type: tel, rules: [phone]}
        - {name: category, label: Category, type: select, options: [one, two], default: one, rules: [choice]}
        - {name: zip, label: Zip, type: text, rules: [zip]}
`
	s := start(t, cfg, server)
	obj := object([]byte(good))
	obj["phone"] = "090-1234-5678"
	values, errs := s.validate(s.Forms[0], obj)
	if len(errs) > 0 || values["category"] != "one" {
		t.Fatal(errs)
	}
	obj["phone"], obj["zip"], obj["category"] = "bad", "abc", "three"
	_, errs = s.validate(s.Forms[0], obj)
	if len(errs) != 3 {
		t.Fatal(errs)
	}
}
