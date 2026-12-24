package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"mime"
	"mime/quotedprintable"
	"net"
	"net/http"
	"net/mail"
	"net/smtp"
	"net/textproto"
	"net/url"
	"slices"
	"strings"
	"time"

	"github.com/flosch/pongo2/v6"
)

func (f *Form) render(values map[string]string) ([]byte, error) {
	m := f.Mail
	translation := m.Translations[m.Locale]
	title, submittedAtLabel := messageLabels(m.Locale)
	type row struct {
		Name, Label, Value string
		Multiline          bool
	}
	rows := make([]row, 0, len(f.Form.Fields))
	now := time.Now()
	ctx := pongo2.Context{
		"mail_locale":        m.Locale,
		"mail_title":         title,
		"submitted_at_label": submittedAtLabel,
		"contact_name":       value(translation.ContactName, m.Contact),
		"homepage_url":       m.Homepage,
		"submitted_at":       now.In(m.location).Format(m.Format),
	}
	for _, x := range f.Form.Fields {
		ctx[x.Name] = values[x.Name]
		rows = append(rows, row{
			Name:      x.Name,
			Label:     value(translation.FieldLabels[x.Name], x.Label),
			Value:     values[x.Name],
			Multiline: x.Type == "textarea",
		})
	}
	ctx["fields"] = rows
	html, e := m.template.Execute(ctx)
	if e != nil {
		return nil, e
	}
	var b bytes.Buffer
	name := value(translation.FromName, m.Name)
	from := (&mail.Address{Name: name, Address: m.From}).String()
	// Base64 keeps typical Japanese names in one encoded word. Some
	// address parsers retain whitespace between adjacent encoded words.
	if encoded := mime.BEncoding.Encode("UTF-8", name); encoded != name {
		from = encoded + " " + (&mail.Address{Address: m.From}).String()
	}
	subject := mime.BEncoding.Encode("UTF-8", value(translation.Subject, m.Subject))
	fmt.Fprintf(&b, "Date: %s\r\nMessage-ID: <%s@%s>\r\nFrom: %s\r\nTo: %s\r\nSubject: %s\r\n", now.Format(time.RFC1123Z), rand.Text(), domain(m.From), from, strings.Join(m.Recipients, ",\r\n "), subject)
	if reply := values[m.Reply]; reply != "" {
		normalized, ok := normalizeAddress(reply)
		if !ok {
			return nil, fmt.Errorf("invalid reply address")
		}
		fmt.Fprintf(&b, "Reply-To: %s\r\n", (&mail.Address{Address: normalized}).String())
	}
	b.WriteString("MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n")
	q := quotedprintable.NewWriter(&b)
	io.WriteString(q, html)
	q.Close()
	return b.Bytes(), nil
}

type outcome int

const (
	rejected outcome = iota
	uncertain
	accepted
)

func (s *Service) smtp(ctx context.Context, m *Mail, msg []byte) outcome {
	host := s.tls.ServerName
	conn, e := new(net.Dialer).DialContext(ctx, "tcp", host+":10028")
	if e != nil {
		return rejected
	}
	return s.transaction(ctx, conn, m, msg)
}
func (s *Service) transaction(ctx context.Context, conn net.Conn, m *Mail, msg []byte) outcome {
	defer conn.Close()
	deadline, _ := ctx.Deadline()
	if conn.SetDeadline(deadline) != nil {
		return rejected
	}
	c, e := smtp.NewClient(conn, s.tls.ServerName)
	if e != nil {
		return rejected
	}
	if ok, _ := c.Extension("STARTTLS"); !ok || c.StartTLS(s.tls) != nil {
		return rejected
	}
	mailbox := (&mail.Address{Address: m.Envelope}).String()
	if c.Mail(mailbox[1:len(mailbox)-1]) != nil {
		return rejected
	}
	for _, r := range m.Recipients {
		if c.Rcpt(r) != nil {
			return rejected
		}
	}
	// Keep the dot writer and the final reply separate. A failed flush
	// may already have delivered the terminator to the server.
	if c.Text.PrintfLine("DATA") != nil {
		return rejected
	}
	if _, _, e = c.Text.ReadResponse(354); e != nil {
		return rejected
	}
	w := c.Text.DotWriter()
	if _, e = w.Write(msg); e != nil {
		return rejected
	}
	if w.Close() != nil {
		return uncertain
	}
	code, _, e := c.Text.ReadResponse(2)
	if e == nil {
		return accepted
	}
	if _, ok := e.(*textproto.Error); ok && code >= 400 && code < 600 {
		return rejected
	}
	return uncertain
}

var admin = &http.Client{
	Timeout:   3 * time.Second,
	Transport: &http.Transport{DisableKeepAlives: true},
	CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	},
}

func lookup(endpoint string, dst any) bool {
	resp, e := admin.Get(endpoint)
	if e != nil {
		return false
	}
	defer resp.Body.Close()
	b, e := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	return e == nil && resp.StatusCode == 200 && json.Unmarshal(b, dst) == nil
}
func (f *Form) checkSender(base string) bool {
	if f.Mail.From == "" {
		slog.Warn("forms sender disabled", "form", f.ID, "outcome", "default_from_unset")
		return true
	}
	var domains []string
	if !lookup(base+"/internal/workload-submission/domains", &domains) || domains == nil {
		return false
	}
	for i, d := range domains {
		domains[i] = normalizeDomain(d)
	}
	if !slices.Contains(domains, domain(f.Mail.From)) || !slices.Contains(domains, domain(f.Mail.Envelope)) {
		slog.Warn("forms sender disabled", "form", f.ID, "outcome", "sender_domain_unmanaged")
		return true
	}
	var active *bool
	if !lookup(base+"/internal/forms/mailbox?address="+url.QueryEscape(f.Mail.Envelope), &active) || active == nil {
		return false
	}
	if !*active {
		slog.Warn("forms sender disabled", "form", f.ID, "outcome", "bounce_mailbox_inactive")
	}
	f.ready.Store(*active)
	return true
}
