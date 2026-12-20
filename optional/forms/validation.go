package main

import (
	"fmt"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	playground "github.com/go-playground/validator/v10"
)

var jpPhoneAllowedChars = regexp.MustCompile(`^[0-9()\-\s]+$`)

type FieldError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func validateJPPhone(fl playground.FieldLevel) bool {
	value := strings.TrimSpace(fl.Field().String())
	if value == "" {
		return true
	}
	if !jpPhoneAllowedChars.MatchString(value) {
		return false
	}

	normalized := strings.NewReplacer("-", "", "(", "", ")", "", " ", "", "\t", "", "\n", "", "\r", "").Replace(value)
	if !strings.HasPrefix(normalized, "0") {
		return false
	}

	switch {
	case strings.HasPrefix(normalized, "0120"), strings.HasPrefix(normalized, "0570"):
		return len(normalized) == 10
	case strings.HasPrefix(normalized, "0800"):
		return len(normalized) == 11
	case strings.HasPrefix(normalized, "050"),
		strings.HasPrefix(normalized, "070"),
		strings.HasPrefix(normalized, "080"),
		strings.HasPrefix(normalized, "090"):
		return len(normalized) == 11
	default:
		return len(normalized) == 10
	}
}

func (s *Service) initRules() {
	s.validator = playground.New()
	require(s.validator.RegisterValidation("jp_phone", validateJPPhone) == nil)
	s.patterns = map[string]*regexp.Regexp{}
	for name, r := range s.Validation {
		require(name != "" && (r.Tag == "") != (r.Pattern == "") && r.Code != "" && r.Message != "")
		if r.Pattern != "" {
			s.patterns[name] = regexp.MustCompile(r.Pattern)
		} else {
			_ = s.validator.Var("test", r.Tag)
		}
	}
}
func (s *Service) initFields(f *Form) {
	f.fields = map[string]bool{}
	f.public = map[string]ValidationRule{}
	require(len(f.Form.Fields) > 0)
	for i := range f.Form.Fields {
		x := &f.Form.Fields[i]
		require(ident.MatchString(x.Name) && !f.fields[x.Name] && !slices.Contains(strings.Fields("fields contact_name homepage_url submitted_at mail_locale mail_title submitted_at_label pongo2 forloop __proto__ constructor prototype"), x.Name) && x.Label != "" && x.MaxLength >= 0)
		require(slices.Contains(strings.Fields("text email tel textarea select url number date time datetime-local month week color range password hidden search"), x.Type))
		if x.Type == "select" {
			require(len(x.Options) > 0)
		}
		f.fields[x.Name] = true
		for _, name := range x.Rules {
			r, ok := s.Validation[name]
			require(ok)
			f.public[name] = r
		}
		if x.Default != "" {
			require(s.check(f, *x, x.Default).Code == "")
		}
	}
}
func (s *Service) check(f *Form, x FieldConfig, v string) FieldError {
	if x.MaxLength > 0 && utf8.RuneCountInString(v) > x.MaxLength {
		return FieldError{"validation_max_length", fmt.Sprintf("must be %d characters or less", x.MaxLength)}
	}
	for _, name := range x.Rules {
		r := s.Validation[name]
		if v == "" && r.Tag != "required" {
			continue
		}
		if p := s.patterns[name]; p != nil {
			if p.MatchString(v) {
				continue
			}
		} else if s.validator.Var(v, r.Tag) == nil {
			continue
		}
		return FieldError{r.Code, r.Message}
	}
	if v == "" {
		if x.Required {
			return FieldError{"validation_required", "is required"}
		}
		return FieldError{}
	}
	if (x.Type == "email" || x.Name == f.Mail.Reply) && !address(v) {
		return FieldError{"validation_is_email", "invalid email address"}
	}
	if x.Type == "select" && !slices.Contains(x.Options, v) {
		return FieldError{"validation_oneof", "invalid selection"}
	}
	return FieldError{}
}
func (s *Service) validate(f *Form, obj map[string]any) (map[string]string, map[string]FieldError) {
	values := map[string]string{}
	errs := map[string]FieldError{}
	for k := range obj {
		if !f.fields[k] {
			errs[k] = FieldError{"validation_unknown", "unknown field"}
		}
	}
	for _, x := range f.Form.Fields {
		v := x.Default
		if raw, ok := obj[x.Name]; ok {
			str, ok := raw.(string)
			if !ok {
				errs[x.Name] = FieldError{"validation_type", "expected string"}
				continue
			}
			v = str
		}
		values[x.Name] = v
		if e := s.check(f, x, v); e.Code != "" {
			errs[x.Name] = e
		}
	}
	return values, errs
}
