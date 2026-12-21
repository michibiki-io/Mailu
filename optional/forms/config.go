package main

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	_ "embed"
	"encoding/pem"
	"errors"
	"io"
	"net/mail"
	"net/url"
	"os"
	"regexp"
	"strings"
	"sync/atomic"
	"time"
	_ "time/tzdata"
	"unicode"

	"github.com/flosch/pongo2/v6"
	"github.com/redis/go-redis/v9"
	"golang.org/x/net/idna"
	"gopkg.in/yaml.v3"
)

//go:embed default_mail_template.html
var embedded string

type Config struct {
	Store string `yaml:"store_url_file"`
	TLS   struct {
		CA   string `yaml:"ca_file"`
		Cert string `yaml:"cert_file"`
		Key  string `yaml:"key_file"`
	} `yaml:"smtp_tls"`
	Limits struct {
		Body     int64 `yaml:"body_bytes"`
		Validate int   `yaml:"validate_concurrency"`
		Send     int   `yaml:"sendmail_concurrency"`
		Hour     int   `yaml:"submissions_per_hour"`
	}
	Introspection struct {
		Endpoint string
		Clients  map[string]*Client
		Timeout  time.Duration
	}
	Validation map[string]ValidationRule
	Forms      []*Form
}

type Client struct {
	ID       string `yaml:"client_id"`
	File     string `yaml:"client_secret_file"`
	Audience string `yaml:"expected_audience"`
	secret   string
}
type Mail struct {
	From         string
	Envelope     string `yaml:"envelope_from"`
	Name         string `yaml:"from_name"`
	Recipients   []string
	Subject      string
	Reply        string `yaml:"reply_to_field"`
	Template     string `yaml:"template_path"`
	Contact      string `yaml:"contact_name"`
	Homepage     string `yaml:"homepage_url"`
	Timezone     string
	Format       string `yaml:"submitted_at_format"`
	Locale       string
	Translations map[string]MailTranslation
	location     *time.Location
	template     *pongo2.Template
}
type Form struct {
	ID     string
	Server struct {
		Path string `yaml:"context_path"`
	}
	Security struct {
		Origins []string `yaml:"allowed_origins"`
		Rate    struct {
			Hour     int `yaml:"submissions_per_hour"`
			Requests int `yaml:"requests_per_minute"`
			Failures int `yaml:"failure_requests_per_minute"`
		} `yaml:"rate_limit"`
		Idempotency struct {
			TTL int `yaml:"ttl_seconds"`
		}
	}
	Authorization map[string]struct{ Client string }
	Mail          Mail
	Form          struct{ Fields []FieldConfig }
	ready         atomic.Bool
	fields        map[string]bool
	public        map[string]ValidationRule
}
type FieldConfig struct {
	Name        string   `yaml:"name" json:"name"`
	Label       string   `yaml:"label" json:"label"`
	Type        string   `yaml:"type" json:"type"`
	Required    bool     `yaml:"required" json:"required"`
	MaxLength   int      `yaml:"max_length" json:"max_length"`
	Default     string   `yaml:"default" json:"default"`
	Placeholder string   `yaml:"placeholder" json:"placeholder"`
	Help        string   `yaml:"help" json:"help"`
	Options     []string `yaml:"options" json:"options"`
	Rules       []string `yaml:"rules" json:"rules"`
}

type ValidationRule struct {
	Tag     string `yaml:"tag" json:"tag"`
	Code    string `yaml:"code" json:"code"`
	Message string `yaml:"message" json:"message"`
	Pattern string `yaml:"pattern" json:"pattern"`
}

var pathRE = regexp.MustCompile(`^(/[a-zA-Z0-9_-]+)+$`)
var ident = regexp.MustCompile(`^[a-zA-Z_][a-zA-Z0-9_]*$`)
var invalid = errors.New("invalid configuration")

func require(ok bool) {
	if !ok {
		panic(invalid)
	}
}
func value(s, d string) string {
	if s == "" {
		return d
	}
	return s
}
func secret(path string) string {
	b, e := os.ReadFile(path)
	s := strings.TrimSpace(string(b))
	require(e == nil && s != "")
	return s
}
func clean(s string) bool { return strings.IndexFunc(s, unicode.IsControl) < 0 }
func address(s string) bool {
	_, ok := normalizeAddress(s)
	return ok
}

func normalizeAddress(s string) (string, bool) {
	a, err := mail.ParseAddress(s)
	if !clean(s) || err != nil || a.Name != "" || a.Address != s || strings.Count(s, "@") != 1 || strings.ContainsAny(s, "<>") {
		return "", false
	}
	local, host, _ := strings.Cut(s, "@")
	normalized := normalizeDomain(host)
	if normalized == "" {
		return "", false
	}
	return local + "@" + normalized, true
}

var quotedLocalPart = regexp.MustCompile(`^"(?:[^"\\]|\\.)+"@([^@\s]+)$`)

func normalizeSender(s string) (string, bool) {
	if !strings.HasPrefix(s, `"`) {
		return normalizeAddress(s)
	}
	match := quotedLocalPart.FindStringSubmatch(s)
	if match == nil || !clean(s) {
		return "", false
	}
	a, err := mail.ParseAddress(s)
	host := normalizeDomain(match[1])
	if err != nil || a.Name != "" || host == "" || !strings.HasSuffix(a.Address, "@"+match[1]) {
		return "", false
	}
	return strings.TrimSuffix(a.Address, "@"+match[1]) + "@" + host, true
}

func normalizeDomain(host string) string {
	ascii, err := idna.Lookup.ToASCII(host)
	if err != nil || strings.HasSuffix(ascii, ".") {
		return ""
	}
	return strings.ToLower(ascii)
}
func domain(s string) string { return strings.ToLower(s[strings.LastIndex(s, "@")+1:]) }

var smtpPEM = regexp.MustCompile(`^(?:[ \t]*\r?\n)*-----BEGIN [A-Z0-9 ]+-----\r?\n[A-Za-z0-9+/=\r\n]+\n-----END [A-Z0-9 ]+-----(?:\r?\n|$)`)

func readSMTPPEM(path string) []byte {
	data, err := os.ReadFile(path)
	require(err == nil && len(bytes.TrimSpace(data)) > 0)
	return data
}

func readSMTPBlock(data []byte) (*pem.Block, []byte) {
	encoded := smtpPEM.Find(data)
	require(len(encoded) > 0)
	block, _ := pem.Decode(encoded)
	require(block != nil)
	return block, data[len(encoded):]
}

func smtpCertificates(data []byte) []*x509.Certificate {
	var certs []*x509.Certificate
	for len(bytes.TrimSpace(data)) > 0 {
		block, rest := readSMTPBlock(data)
		require(block.Type == "CERTIFICATE")
		cert, err := x509.ParseCertificate(block.Bytes)
		require(err == nil)
		certs = append(certs, cert)
		data = rest
	}
	return certs
}

func smtpTrustPool(path string) *x509.CertPool {
	pool := x509.NewCertPool()
	for _, cert := range smtpCertificates(readSMTPPEM(path)) {
		pool.AddCert(cert)
	}
	return pool
}

func smtpClientCertificate(certPath, keyPath string) tls.Certificate {
	certPEM := readSMTPPEM(certPath)
	keyPEM := readSMTPPEM(keyPath)
	// The standard loader checks the key pair but can skip extra PEM data.
	chain := smtpCertificates(certPEM)
	block, rest := readSMTPBlock(keyPEM)
	require(len(bytes.TrimSpace(rest)) == 0)
	require(block.Type == "PRIVATE KEY" || block.Type == "RSA PRIVATE KEY" || block.Type == "EC PRIVATE KEY")
	cert, err := tls.X509KeyPair(certPEM, keyPEM)
	require(err == nil && len(cert.Certificate) == len(chain))
	for i, parsed := range chain {
		require(bytes.Equal(cert.Certificate[i], parsed.Raw))
	}
	return cert
}

func load(data []byte, mount, host string) (s *Service, err error) {
	// Validator panics on unknown tags. Treat all setup failures as unavailable.
	defer func() {
		if recover() != nil {
			s = nil
			err = invalid
		}
	}()
	c := new(Config)
	l := &c.Limits
	l.Body, l.Validate, l.Send, l.Hour = 65536, 16, 4, 100
	a := &c.Introspection
	a.Timeout = 3 * time.Second
	d := yaml.NewDecoder(bytes.NewReader(data))
	d.KnownFields(true)
	require(d.Decode(c) == nil && d.Decode(new(any)) == io.EOF)
	require(pathRE.MatchString(mount) && len(c.Forms) > 0 && l.Body > 0 && l.Body < 1<<62 && l.Validate > 0 && l.Send > 0 && l.Hour > 0)
	u, e := url.Parse(a.Endpoint)
	require(e == nil && u.Scheme == "https" && origin("https://"+u.Host) != "" && u.User == nil && !strings.Contains(a.Endpoint, "#") && !strings.HasSuffix(u.Host, ":") && a.Timeout > 0)
	ids, auds, secrets, used := map[string]bool{}, map[string]bool{}, map[string]bool{}, map[string]bool{}
	for name, v := range a.Clients {
		v.secret = secret(v.File)
		require(strings.TrimSpace(name) != "" && strings.TrimSpace(v.ID) != "" && strings.TrimSpace(v.Audience) != "" && !ids[v.ID] && !auds[v.Audience] && !secrets[v.secret])
		ids[v.ID], auds[v.Audience], secrets[v.secret] = true, true, true
	}
	var certs []tls.Certificate
	switch value(os.Getenv("WORKLOAD_SUBMISSION_MODE"), "mtls") {
	case "mtls":
		certs = []tls.Certificate{smtpClientCertificate(c.TLS.Cert, c.TLS.Key)}
	case "cilium":
		require(c.TLS.Cert == "" && c.TLS.Key == "" && host == "workload-smtp")
	default:
		require(false)
	}
	roots := smtpTrustPool(c.TLS.CA)
	require(host == "smtp" || host == "workload-smtp")
	s = &Service{Config: c, tls: &tls.Config{RootCAs: roots, Certificates: certs, ServerName: host, MinVersion: tls.VersionTLS12}, routes: map[string]*Form{}, slots: map[string]chan struct{}{"validate": make(chan struct{}, l.Validate), "sendmail": make(chan struct{}, l.Send)}, issuer: httpClient(a.Timeout)}
	s.initRules()
	forms := map[string]bool{}
	for _, f := range c.Forms {
		require(pathRE.MatchString("/"+f.ID) && !strings.Contains(f.ID, "/") && !forms[f.ID] && pathRE.MatchString(f.Server.Path))
		forms[f.ID] = true
		prefix := mount + f.Server.Path + "/api/v1/"
		require(len(f.Authorization) == 2)
		for op := range s.slots {
			name := f.Authorization[op].Client
			require(a.Clients[name] != nil && !used[name])
			used[name] = true
		}
		for _, op := range []string{"schema", "validate", "sendmail"} {
			require(s.routes[prefix+op] == nil)
			s.routes[prefix+op] = f
		}
		require(len(f.Security.Origins) > 0)
		for _, o := range f.Security.Origins {
			require(origin(o) != "")
		}
		r := f.Security.Rate
		n := len(f.Mail.Recipients)
		require(n > 0 && n <= l.Hour && n <= r.Hour && r.Requests > 0 && r.Failures > 0 && f.Security.Idempotency.TTL > 30)
		s.initFields(f)
		f.initMail()
	}
	opt, e := redis.ParseURL(secret(c.Store))
	require(e == nil)
	opt.MaxRetries = -1
	opt.DialerRetries = 1
	opt.ContextTimeoutEnabled = true
	s.db = redis.NewClient(opt)
	return s, nil
}

func (f *Form) UnmarshalYAML(node *yaml.Node) error {
	// Decode the same node strictly after applying per-form defaults.
	type raw Form
	f.Security.Rate.Hour = 20
	f.Security.Rate.Requests = 60
	f.Security.Rate.Failures = 20
	f.Security.Idempotency.TTL = 600
	b, e := yaml.Marshal(node)
	if e != nil {
		return e
	}
	d := yaml.NewDecoder(bytes.NewReader(b))
	d.KnownFields(true)
	return d.Decode((*raw)(f))
}
func (f *Form) initMail() {
	m := &f.Mail
	if m.From == "" {
		m.From, _ = normalizeAddress("forms@" + os.Getenv("DOMAIN"))
	} else {
		var ok bool
		m.From, ok = normalizeSender(m.From)
		require(ok)
	}
	var ok bool
	m.Envelope, ok = normalizeSender(m.Envelope)
	require(ok && clean(m.Name) && clean(m.Subject) && strings.TrimSpace(m.Subject) != "" && (m.Reply == "" || f.fields[m.Reply]))
	m.Envelope = strings.ToLower(m.Envelope)
	m.Locale = value(m.Locale, "en")
	require(validMailLocale(m.Locale))
	for locale, translation := range m.Translations {
		require(validMailLocale(locale) && clean(translation.FromName) && clean(translation.Subject))
		require(translation.Subject == "" || strings.TrimSpace(translation.Subject) != "")
		for field, label := range translation.FieldLabels {
			require(f.fields[field] && strings.TrimSpace(label) != "")
		}
	}
	seen := map[string]bool{}
	for i, recipient := range m.Recipients {
		normalized, valid := normalizeAddress(recipient)
		normalized = strings.ToLower(normalized)
		require(valid && !seen[normalized])
		seen[normalized] = true
		m.Recipients[i] = normalized
	}
	var e error
	m.location, e = time.LoadLocation(value(m.Timezone, "UTC"))
	require(e == nil)
	m.Format = value(m.Format, "2006-01-02 15:04:05 MST")
	if m.Template == "" {
		m.template, e = pongo2.FromString(embedded)
	} else {
		m.template, e = pongo2.FromFile(m.Template)
	}
	require(e == nil)
}
