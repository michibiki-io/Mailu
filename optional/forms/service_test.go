package main

import (
	"context"
	"crypto/tls"
	"encoding/pem"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

const api = "/nested/mail/forms/contact/api/v1/"
const good = `{"email":"person@example.org","message":"<b>hello</b>"}`
const allowed = "https://www.example.com:443"

func fixture(t *testing.T) (string, tls.Certificate) {
	t.Helper()
	t.Setenv("DOMAIN", "example.com")
	t.Setenv("WORKLOAD_SUBMISSION_ENABLED", "true")
	dir := t.TempDir()
	server := httptest.NewTLSServer(nil)
	cert := server.TLS.Certificates[0]
	server.Close()
	crt := string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert.Certificate[0]}))
	for name, contents := range map[string]string{
		"store":   value(os.Getenv("TEST_REDIS"), "redis://127.0.0.1:1"),
		"smtp-ca": crt,
	} {
		if err := os.WriteFile(dir+"/"+name, []byte(contents), 0600); err != nil {
			t.Fatal(err)
		}
	}
	b, err := os.ReadFile("examples/forms.yaml")
	if err != nil {
		t.Fatal(err)
	}
	return strings.ReplaceAll(string(b), "/etc/mailu/forms-secrets", dir), cert
}
func start(t *testing.T, cfg string) *Service {
	t.Helper()
	s, e := load([]byte(cfg), "/nested/mail/forms", "workload-smtp")
	if e != nil {
		t.Fatal(e)
	}
	s.Forms[0].ready.Store(true)
	t.Cleanup(func() { s.db.Close() })
	return s
}
func call(s *Service, op, body, key string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", api+op, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json; charset=UTF-8")
	r.Header.Set("Origin", allowed)
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	s.ServeHTTP(w, r)
	return w
}
func TestConfig(t *testing.T) {
	cfg, _ := fixture(t)
	addresses := strings.NewReplacer("bounces@example.com", `'"Bounces"@EXAMPLE.COM'`, "sales@example.com", "Sales@EXAMPLE.COM")
	s := start(t, addresses.Replace(cfg))
	for _, form := range s.Forms {
		if form.Mail.Envelope != "bounces@example.com" || form.Mail.Recipients[0] != "sales@example.com" {
			t.Fatalf("expected canonical local mailboxes, got %q and %v", form.Mail.Envelope, form.Mail.Recipients)
		}
	}
	for _, pair := range [][2]string{{"600", "30"}, {"email, label", "fields, label"}, {"message, label", "email, label"}, {"recipients:", "bad:"}, {"[sales@example.com]", "[sales@example.com, sales@example.com]"}, {"[required, length]", "[missing]"}, {"tag: max=4000", "pattern: '['"}, {"subject: Web お問い合わせ", "subject: \"a\\nb\""}, {"submissions_per_hour: 20", "submissions_per_hour: 0"}} {
		if _, e := load([]byte(strings.Replace(cfg, pair[0], pair[1], 1)), "/forms", "workload-smtp"); e == nil {
			t.Errorf("accepted %v", pair)
		}
	}
}

func TestExplicitMailTemplate(t *testing.T) {
	cfg, _ := fixture(t)
	t.Chdir(t.TempDir())
	cfg = strings.Replace(cfg, "      envelope_from:", "      template_path: default_mail_template.html\n      envelope_from:", 1)
	if s, err := load([]byte(cfg), "/forms", "workload-smtp"); s != nil || err == nil {
		t.Fatal("accepted missing explicit mail template")
	}
	if err := os.WriteFile("default_mail_template.html", []byte("<p>Operator template {{ message }}</p>"), 0600); err != nil {
		t.Fatal(err)
	}
	s := start(t, cfg)
	message, err := s.Forms[0].render(map[string]string{"message": "<fixture>"})
	if err != nil || !strings.Contains(string(message), "Operator template &lt;fixture&gt;") {
		t.Fatalf("explicit template was not rendered: %v", err)
	}
}

func TestSubmissionTargetAndEnablement(t *testing.T) {
	cfg, _ := fixture(t)
	for _, host := range []string{"workload-smtp", "workload-smtp.mailu.svc.cluster.local"} {
		s, err := load([]byte(cfg), "/forms", host)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { s.db.Close() })
		if s.tls.ServerName != host || s.tls.RootCAs == nil || len(s.tls.Certificates) != 0 {
			t.Fatal("SMTP must verify the server without presenting a client certificate")
		}
	}
	for _, host := range []string{"smtp", "127.0.0.1", "workload-smtp:587"} {
		checked, err := load([]byte(cfg), "/nested/mail/forms", host)
		if err != nil {
			t.Fatal(err)
		}
		defer checked.db.Close()
		if checked.tls.ServerName != "" {
			t.Errorf("accepted invalid submission host %q", host)
		}
		if code := call(checked, "sendmail", good, "").Code; code != 503 {
			t.Errorf("invalid host sendmail = %d, want 503", code)
		}
	}
	t.Setenv("WORKLOAD_SUBMISSION_ENABLED", "false")
	s := start(t, cfg)
	if code := call(s, "sendmail", good, "").Code; code != 503 {
		t.Fatalf("disabled sendmail = %d, want 503", code)
	}
}

func TestSMTPPEMFiles(t *testing.T) {
	for _, file := range []struct{ setting, name, label string }{
		{"ca_file:", "smtp-ca", "CERTIFICATE"},
	} {
		t.Run(file.name, func(t *testing.T) {
			cfg, _ := fixture(t)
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
				s, err := load([]byte(cfg), "/nested/mail/forms", "workload-smtp")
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
			start(t, cfg)
		})
	}
}
func TestHTTP(t *testing.T) {
	cfg, _ := fixture(t)
	s := start(t, cfg)
	for _, tc := range []struct {
		method, op, origin, media, body, key, preflight, headers string
		code                                                     int
	}{
		{"GET", "schema", "", "", "", "", "", "", 200},
		{"GET", "schema", "https://bad.example", "", "", "", "", "", 403},
		{"GET", "schema/", allowed, "", "", "", "", "", 404},
		{"GET", "%73chema", allowed, "", "", "", "", "", 404},
		{"PUT", "sendmail", allowed, "", "", "", "", "", 405},
		{"OPTIONS", "validate", allowed, "", "", "", "POST", "content-type, idempotency-key", 204},
		{"OPTIONS", "sendmail", allowed, "", "", "", "POST", "authorization", 403},
		{"OPTIONS", "schema", allowed, "", "", "", "POST", "", 403},
		{"OPTIONS", "sendmail", "", "", "", "", "POST", "", 403},
		{"POST", "sendmail", "", "", "", "", "", "", 403},
		{"POST", "validate", allowed, "", strings.Repeat("x", 65537), "", "", "", 413},
		{"POST", "sendmail", allowed, "text/plain", "", "", "", "", 415},
		{"POST", "validate", allowed, "application/json", "{", "", "", "", 400},
		{"POST", "sendmail", allowed, "application/json", good, "bad key", "", "", 400},
		{"POST", "validate", allowed, "application/json", good, "", "", "", 200},
	} {
		r := httptest.NewRequest(tc.method, api+tc.op, strings.NewReader(tc.body))
		for k, v := range map[string]string{
			"Origin": tc.origin, "Content-Type": tc.media, "Idempotency-Key": tc.key,
			"Access-Control-Request-Method": tc.preflight, "Access-Control-Request-Headers": tc.headers,
		} {
			if v != "" {
				r.Header.Set(k, v)
			}
		}
		w := httptest.NewRecorder()
		s.ServeHTTP(w, r)
		if w.Code != tc.code {
			t.Errorf("%s %s got %d want %d", tc.method, tc.op, w.Code, tc.code)
		}
		if tc.origin == allowed && tc.code != 404 && (w.Header().Get("Access-Control-Allow-Origin") != allowed || w.Header().Get("Access-Control-Expose-Headers") != "Retry-After") {
			t.Error("CORS")
		}
		if tc.code == 204 && w.Header().Get("Access-Control-Allow-Headers") != "Content-Type, Idempotency-Key" {
			t.Error("preflight headers")
		}
		if tc.op == "schema" && tc.code == 200 && (!strings.Contains(w.Body.String(), strings.TrimSuffix(api, "/")) || strings.Contains(w.Body.String(), "sales@")) {
			t.Error("schema")
		}
	}
}

func TestSharedState(t *testing.T) {
	if os.Getenv("TEST_REDIS") == "" {
		t.Skip("use tests/forms/unit.sh")
	}
	cfg, _ := fixture(t)
	s, other := start(t, cfg), start(t, cfg)
	attempts := 0
	deliver := func(ctx context.Context, m *Mail, b []byte) outcome {
		if strings.Contains(string(b), "<b>hello") || !strings.Contains(string(b), "forms@example.com") {
			t.Error("unsafe message")
		}
		attempts++
		return accepted
	}
	s.deliver, other.deliver = deliver, deliver
	post := func(service *Service, op, body, key string, want int) string {
		t.Helper()
		w := call(service, op, body, key)
		if w.Code != want {
			t.Errorf("%s with key %q got %d want %d", op, key, w.Code, want)
		}
		if want == 429 && w.Header().Get("Retry-After") == "" {
			t.Error("missing Retry-After")
		}
		return w.Body.String()
	}
	a := post(s, "validate", "{}", "", 400)
	if b := post(s, "sendmail", "{}", "", 400); a != b || !strings.Contains(a, "validation_required") {
		t.Error("field errors")
	}
	post(s, "sendmail", good, "one", 200)
	post(other, "sendmail", good, "one", 200)
	post(other, "sendmail", strings.Replace(good, "hello", "new", 1), "one", 409)
	if attempts != 1 {
		t.Fatal("duplicate")
	}
	for _, test := range []struct {
		key  string
		out  outcome
		want int
	}{{"uncertain", uncertain, 409}, {"rejected", rejected, 200}} {
		s.deliver = func(context.Context, *Mail, []byte) outcome { return test.out }
		post(s, "sendmail", good, test.key, 503)
		post(other, "sendmail", good, test.key, test.want)
	}
	for _, service := range []*Service{s, other} {
		service.Forms[0].Mail.Recipients = []string{"a@example.com", "b@example.com"}
		service.Forms[0].Security.Rate.Hour = 7
		service.deliver = deliver
	}
	post(s, "sendmail", good, "quota1", 200)
	post(other, "sendmail", good, "quota2", 429)
	post(other, "sendmail", good, "quota1", 200)

	// Check the same global quota across a separate form on the other replica.
	total, err := s.db.ZCard(context.Background(), "global").Result()
	if err != nil {
		t.Fatal(err)
	}
	other.Forms[0].ID = "second-form"
	other.Limits.Hour = int(total) + 1
	post(other, "sendmail", good, "global", 429)

	other.db.Close()
	post(other, "validate", good, "", 200)
	post(other, "validate", "{}", "", 400)
	post(other, "sendmail", good, "unavailable", 503)
	post(other, "sendmail", good, "", 503)
	if attempts != 3 {
		t.Errorf("unexpected number of deliveries: %d", attempts)
	}
}

func TestConcurrencyAndReservation(t *testing.T) {
	if os.Getenv("TEST_REDIS") == "" {
		t.Skip("use tests/forms/unit.sh")
	}
	cfg, _ := fixture(t)
	cfg = strings.Replace(cfg, "id: contact", "id: contention", 1)
	a, b := start(t, cfg), start(t, cfg)
	a.slots["validate"] = make(chan struct{}, 1)
	a.slots["sendmail"] = make(chan struct{}, 1)
	a.slots["validate"] <- struct{}{}
	if w := call(a, "validate", good, ""); w.Code != 429 || w.Header().Get("Retry-After") != "1" {
		t.Fatal("slot did not reject early")
	}
	entered, release := make(chan struct{}), make(chan struct{})
	a.deliver = func(context.Context, *Mail, []byte) outcome { close(entered); <-release; return accepted }
	b.deliver = func(context.Context, *Mail, []byte) outcome { t.Error("second delivery"); return rejected }
	result := make(chan int, 1)
	go func() { result <- call(a, "sendmail", good, "same").Code }()
	select {
	case <-entered:
	case code := <-result:
		t.Fatalf("unexpected early response %d", code)
	case <-time.After(5 * time.Second):
		t.Fatal("delivery timeout")
	}
	busy := call(a, "sendmail", good, "another-key")
	w := call(b, "sendmail", good, "same")
	close(release)
	if busy.Code != 429 || busy.Header().Get("Retry-After") != "1" {
		t.Errorf("sendmail concurrency limit returned %d", busy.Code)
	}
	if <-result != 200 || w.Code != 409 {
		t.Fatal("reservation not exclusive")
	}
	// The same key on another form must be independent.
	b.Forms[0].ID = "different"
	b.deliver = func(context.Context, *Mail, []byte) outcome { return rejected }
	if w := call(b, "sendmail", good, "same"); w.Code != 503 {
		t.Error(w.Code)
	}
}

func TestSubmissionResultRecordingFailure(t *testing.T) {
	if os.Getenv("TEST_REDIS") == "" {
		t.Skip("use tests/forms/unit.sh")
	}
	cfg, _ := fixture(t)
	cfg = strings.Replace(cfg, "id: contact", "id: recording-failure", 1)
	first, other := start(t, cfg), start(t, cfg)
	delivered := false
	first.deliver = func(context.Context, *Mail, []byte) outcome {
		delivered = true
		if err := first.db.Close(); err != nil {
			t.Error(err)
		}
		return accepted
	}
	other.deliver = func(context.Context, *Mail, []byte) outcome {
		t.Error("duplicate delivery after SMTP acceptance")
		return rejected
	}
	if w := call(first, "sendmail", good, "lost-result"); w.Code != 503 {
		t.Errorf("result recording failure returned %d", w.Code)
	}
	if !delivered {
		t.Fatal("initial delivery did not reach SMTP")
	}
	if w := call(other, "sendmail", good, "lost-result"); w.Code != 409 {
		t.Errorf("retry after result recording failure returned %d", w.Code)
	}
}

func TestSubmissionReservesTimeToReleaseKey(t *testing.T) {
	if os.Getenv("TEST_REDIS") == "" {
		t.Skip("use tests/forms/unit.sh")
	}
	cfg, _ := fixture(t)
	s := start(t, cfg)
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
	cfg, _ := fixture(t)
	cfg = strings.Replace(cfg, "validation:\n  required:", `validation:
  phone: {tag: jp_phone, code: phone, message: phone}
  choice: {tag: oneof=one two, code: choice, message: choice}
  zip: {pattern: '^[0-9]{3}$', code: zip, message: zip}
  required:`, 1)
	cfg += `        - {name: phone, label: Phone, type: tel, rules: [phone]}
        - {name: category, label: Category, type: select, options: [one, two], default: one, rules: [choice]}
        - {name: zip, label: Zip, type: text, rules: [zip]}
`
	s := start(t, cfg)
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
