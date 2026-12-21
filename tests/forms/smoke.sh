#!/usr/bin/env bash
set -euo pipefail
export MAILU_FORWARD_TLS_DIR MAILU_FORWARD_ADMIN_IMAGE MAILU_FORWARD_POSTFIX_IMAGE MAILU_FORWARD_RSPAMD_IMAGE
MAILU_FORWARD_ADMIN_IMAGE=${MAILU_FORWARD_ADMIN_IMAGE:-mailu-test/mailu-admin:local}
MAILU_FORWARD_POSTFIX_IMAGE=${MAILU_FORWARD_POSTFIX_IMAGE:-mailu-test/mailu-postfix:local}
MAILU_FORWARD_RSPAMD_IMAGE=${MAILU_FORWARD_RSPAMD_IMAGE:-mailu-test/mailu-rspamd:local}
MAILU_FORWARD_TLS_DIR=$(mktemp -d)
dir=$MAILU_FORWARD_TLS_DIR
compose=(docker compose -p forms45-$$ -f tests/forwarding/compose.yaml -f tests/forms/compose.yaml)
cleanup() {
    if (( $? )); then "${compose[@]}" logs --tail 40; fi
    "${compose[@]}" down -v
    rm -rf "$dir"
}
trap cleanup EXIT
mkdir "$dir"/{client,server,overrides,tunnel}
cat tests/forwarding/postfix.cf >"$dir/postfix.cf"
cert() {
    openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj "/CN=$1" \
        -addext "subjectAltName=DNS:$1,DNS:issuer,DNS:webfront" -out "$2" -keyout "$3" 2>/dev/null
}
cert workload-smtp "$dir/cert.pem" "$dir/key.pem"
cert workload-smtp-tunnel "$dir/tunnel/receiver.pem" "$dir/tunnel/receiver.key"
cert forms "$dir/tunnel/forms.pem" "$dir/tunnel/forms.key"
cert untrusted "$dir/client/untrusted-cert" "$dir/client/untrusted-key"
cp "$dir/tunnel/receiver.pem" "$dir/tunnel/receiver-ca.pem"
cp "$dir/tunnel/receiver.pem" "$dir/client/receiver-ca"
cp "$dir/tunnel/forms.pem" "$dir/tunnel/workload-ca.pem"
cp "$dir/key.pem" "$dir/server/server.key"
cp "$dir/cert.pem" "$dir/server/server.pem"
cp "$dir/cert.pem" "$dir/client/smtp-ca"
chmod 644 "$dir/tunnel/"*.key
echo redis://store:6379 >"$dir/client/store"
for op in validate sendmail; do echo test-$op >"$dir/client/$op"; done
sed -e 's/auth.example.com/issuer:8443/' -e "s/bounces@example.com/'\"Local\"@MAIL.EXAMPLE'/" \
    -e 's/sales@example.com/submission-alias@mail.example, form-test@outside.example/' optional/forms/examples/forms.yaml >"$dir/forms.yaml"
"${compose[@]}" up -d admin redis antispam relay smtp issuer store webfront postfix-tunnel
"${compose[@]}" run --rm --no-deps check offline
"${compose[@]}" up -d forms forms-tunnel workload workload-tunnel
"${compose[@]}" run --rm --no-deps check direct
"${compose[@]}" exec -T workload python3 /submission.py tunnel-reject
"${compose[@]}" exec -T workload python3 /submission.py
if "${compose[@]}" logs --no-color antispam | grep -F 'guest@example.org' >/dev/null; then
    echo 'The scanner logged the synthetic visitor address' >&2
    exit 1
fi
"${compose[@]}" exec -T forms /forms health
"${compose[@]}" exec -T forms /forms metrics
"${compose[@]}" exec -T webfront sh -ec '
    test "$(curl -ks -o /dev/null -w "%{http_code}" https://webfront/api/v1/)" = 200
    test "$(curl -ks -o /dev/null -w "%{http_code}" https://webfront/internal/workload-submission/domains)" = 404
    test "$(curl -fsS "http://admin:8080/internal/forms/mailbox?address=local%40desk%40mail.example")" = false
    test "$(getent hosts forms-http | awk "{print \$1}")" = 172.31.98.2
    ! curl -fsS --max-time 2 http://forms:18080/forms/contact/api/v1/schema
'
TRUSTED=172.30.247.240 "${compose[@]}" up -d --no-deps webfront
"${compose[@]}" run --rm --no-deps check trusted_tls
printf '%s\n' 'location = /forms/contact/api/v1/schema { return 204; }' > "$dir/overrides/forms.conf"
"${compose[@]}" restart webfront
"${compose[@]}" run --rm --no-deps check direct_conflict
FORMS_TEST_FRONT_ENABLED=false "${compose[@]}" up -d --no-deps webfront
"${compose[@]}" run --rm --no-deps check direct_conflict
FORMS_TEST_FRONT_ENABLED=true "${compose[@]}" up -d --no-deps webfront
rm "$dir/overrides/forms.conf"
export FLAVOR=notls TRUSTED=172.30.247.240
for WEB_BASE_PATH in /mailu /nested/mail; do
    export WEB_BASE_PATH
    "${compose[@]}" up -d --no-deps webfront forms forms-tunnel
    "${compose[@]}" run --rm --no-deps check external "$WEB_BASE_PATH"
done
export FORMS_TEST_ROOT_REDIRECT=/fallback
printf 'location %s/forms/ { return 204; }\n' "$WEB_BASE_PATH" > "$dir/overrides/forms.conf"
"${compose[@]}" up -d --no-deps webfront
"${compose[@]}" run --rm --no-deps check existing_location "$WEB_BASE_PATH"

warnings_before=$("${compose[@]}" logs --no-color webfront | grep -Fc 'Existing nginx location overlaps the Forms mount')
printf '%s\n' 'include /overrides/long-prefix.inc;' > "$dir/overrides/forms.conf"
printf 'location %s/forms/contact/api/v1/validate { return 204; }\n' "$WEB_BASE_PATH" > "$dir/overrides/long-prefix.inc"
"${compose[@]}" restart webfront
"${compose[@]}" run --rm --no-deps check existing_prefix "$WEB_BASE_PATH"
warnings_after=$("${compose[@]}" logs --no-color webfront | grep -Fc 'Existing nginx location overlaps the Forms mount')
test "$warnings_after" -gt "$warnings_before"
printf '%s\n' 'location /app { return 302 /app/#/login; }' > "$dir/overrides/forms.conf"
printf 'location ~ ^%s/forms/contact/api/v1/schema$ { return 204; }\n' "$WEB_BASE_PATH" >> "$dir/overrides/forms.conf"
"${compose[@]}" restart webfront
"${compose[@]}" run --rm --no-deps check existing_regex "$WEB_BASE_PATH"
regex_warnings=$("${compose[@]}" logs --no-color webfront | grep -Fc 'Existing nginx location overlaps the Forms mount')
test "$regex_warnings" -gt "$warnings_after"
printf 'location ~ ^(%s)/forms/contact/api/v1/schema$ { return 204; }\n' "$WEB_BASE_PATH" > "$dir/overrides/forms.conf"
"${compose[@]}" restart webfront
"${compose[@]}" run --rm --no-deps check existing_regex "$WEB_BASE_PATH"
"${compose[@]}" logs --no-color webfront | grep -F 'Cannot establish that an existing nginx location is disjoint' >/dev/null
printf 'location ~ ^%s/custom/(public|private)/ { return 204; }\n' "$WEB_BASE_PATH" > "$dir/overrides/forms.conf"
printf '%s\n' 'location ~ ^/\.well-known/custom/ { return 204; }' >> "$dir/overrides/forms.conf"
"${compose[@]}" restart webfront
"${compose[@]}" run --rm --no-deps check external "$WEB_BASE_PATH"
rm "$dir/overrides/forms.conf"
export FORMS_TEST_FRONT_ENABLED=false FORMS_TEST_ROOT_REDIRECT=/fallback
"${compose[@]}" up -d --no-deps webfront
"${compose[@]}" run --rm --no-deps check disabled "$WEB_BASE_PATH"
printf 'location %s/forms/ { return 204; }\n' "$WEB_BASE_PATH" > "$dir/overrides/forms.conf"
"${compose[@]}" restart webfront
"${compose[@]}" run --rm --no-deps check existing_location "$WEB_BASE_PATH"

# Standard nginx prefix locations must retain requests when Forms overlaps.
unlink "$dir/overrides/forms.conf"
WEB_BASE_PATH= WEB_FORMS=/healthcheck FORMS_TEST_FRONT_ENABLED=true "${compose[@]}" up -d --no-deps webfront
"${compose[@]}" run --rm --no-deps check standard_prefix
"${compose[@]}" logs --no-color webfront | grep -F 'Forms mount overlaps a reserved Mailu location' >/dev/null

# A reserved descendant still works, while unclaimed Forms paths do not
# inherit the configurable Web root redirect.
printf '%s\n' 'location = /landing { return 204; }' > "$dir/overrides/landing.conf"
export WEB_BASE_PATH= FLAVOR=cert FORMS_TEST_FRONT_ENABLED=true FORMS_TEST_ROOT_REDIRECT=/landing
WEB_FORMS=/mail FORMS_TEST_API=false "${compose[@]}" up -d --no-deps webfront
"${compose[@]}" run --rm --no-deps check reserved_ancestor

# Give Forms a larger limit than the main nginx server and exercise the
# configured boundary through the actual public proxy.
sed -i 's/body_bytes: 65536/body_bytes: 12582912/' "$dir/forms.yaml"
FORMS_TEST_MESSAGE_SIZE_LIMIT=1048576 "${compose[@]}" up -d --force-recreate --no-deps forms forms-tunnel webfront
"${compose[@]}" run --rm --no-deps check body_limit
