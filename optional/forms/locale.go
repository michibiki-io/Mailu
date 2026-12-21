package main

// MailTranslation changes the operator-authored parts of the delivered message.
// Field labels are keyed by the same stable IDs as the public schema.
type MailTranslation struct {
	FromName    string `yaml:"from_name"`
	Subject     string
	ContactName string            `yaml:"contact_name"`
	FieldLabels map[string]string `yaml:"field_labels"`
}

func validMailLocale(locale string) bool {
	return locale == "en" || locale == "ja"
}

func messageLabels(locale string) (title, submittedAt string) {
	if locale == "ja" {
		return "新しいお問い合わせ", "受付日時"
	}
	return "New website inquiry", "Submitted at"
}
