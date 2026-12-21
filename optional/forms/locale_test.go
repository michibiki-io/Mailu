package main

import (
	"bytes"
	"io"
	"mime"
	"mime/quotedprintable"
	"net/mail"
	"strings"
	"testing"
)

func TestMailRenderLocale(t *testing.T) {
	f := &Form{Mail: Mail{
		From:       "forms@example.com",
		Envelope:   "bounce@example.com",
		Recipients: []string{"sales@example.com"},
		Subject:    "New inquiry",
		Name:       "Contact desk",
		Translations: map[string]MailTranslation{
			"ja": {
				Subject:     "お問い合わせ",
				FromName:    "お問い合わせ窓口",
				ContactName: "サンプル株式会社",
				FieldLabels: map[string]string{"message": "お問い合わせ内容"},
			},
		},
	}}
	f.Form.Fields = []FieldConfig{
		{Name: "email", Label: "Email", Type: "email"},
		{Name: "message", Label: "Message", Type: "textarea"},
	}
	f.fields = map[string]bool{"email": true, "message": true}

	for _, test := range []struct {
		locale, title, label, timeLabel, subject, from string
	}{
		{"en", "New website inquiry", "Message", "Submitted at", "New inquiry", "Contact desk"},
		{"ja", "新しいお問い合わせ", "お問い合わせ内容", "受付日時", "お問い合わせ", "お問い合わせ窓口"},
	} {
		t.Run(test.locale, func(t *testing.T) {
			f.Mail.Locale = test.locale
			f.initMail()
			raw, err := f.render(map[string]string{
				"email":   "visitor@example.com",
				"message": "Original <b>原文</b> & text\n次の行",
			})
			if err != nil {
				t.Fatal(err)
			}
			message, err := mail.ReadMessage(bytes.NewReader(raw))
			if err != nil {
				t.Fatal(err)
			}
			subject, err := new(mime.WordDecoder).DecodeHeader(message.Header.Get("Subject"))
			if err != nil || subject != test.subject {
				t.Fatalf("subject = %q, error = %v", subject, err)
			}
			from, err := mail.ParseAddress(message.Header.Get("From"))
			if err != nil || from.Name != test.from || from.Address != f.Mail.From {
				t.Fatalf("From = %v, error = %v", from, err)
			}

			body, err := io.ReadAll(quotedprintable.NewReader(message.Body))
			if err != nil {
				t.Fatal(err)
			}
			html := string(body)
			for _, text := range []string{
				`lang="` + test.locale + `"`, test.title, test.label, test.timeLabel,
				"Original &lt;b&gt;原文&lt;/b&gt; &amp; text<br",
				"次の行",
			} {
				if !strings.Contains(html, text) {
					t.Errorf("rendered body does not include %q", text)
				}
			}
			if strings.Contains(html, "Original <b>") || f.Form.Fields[1].Label != "Message" {
				t.Fatal("rendering interpreted submitted HTML or changed the public label")
			}
			if strings.Count(html, "background-color:#e5f1fa;") != 1 ||
				!strings.Contains(html, "background-color:#e5f1fa;\">Original") {
				t.Fatal("the textarea background must apply only to the textarea value")
			}
		})
	}
}
