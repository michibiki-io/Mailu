#!/usr/bin/env bash
set -euo pipefail

export MAILU_FORWARD_TLS_DIR
MAILU_FORWARD_TLS_DIR=$(mktemp -d)
project="mailu-forwarding-$$"
compose=(docker compose -p "$project" -f tests/forwarding/compose.yaml)

cleanup() {
    local status=$?
    if (( status != 0 )); then
        "${compose[@]}" logs --no-color || true
        "${compose[@]}" exec -T smtp postqueue -p || true
    fi
    "${compose[@]}" down -v || true
    rm -rf "$MAILU_FORWARD_TLS_DIR"
}
trap cleanup EXIT

openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj '/CN=relay' \
    -keyout "$MAILU_FORWARD_TLS_DIR/key.pem" -out "$MAILU_FORWARD_TLS_DIR/cert.pem"

if (( $# == 0 )); then
    set -- unset false true
fi
for value in "$@"; do
    if [[ $value = unset ]]; then
        unset FORWARD_AS_MAILBOX
    else
        export FORWARD_AS_MAILBOX=$value
    fi
    "${compose[@]}" up -d admin redis antispam relay smtp
    "${compose[@]}" run --rm --no-deps check "$value"
    if [[ $value = true ]]; then
        service='127.0.0.1:10027/inet/smtpd_client_restrictions'
        "${compose[@]}" exec -T smtp postconf -P "$service=defer"
        "${compose[@]}" exec -T smtp postfix reload
        "${compose[@]}" run --rm --no-deps check hold
        "${compose[@]}" exec -T smtp postqueue -p | grep 'Mailbox forwarding submission deferred'
        FORWARD_AS_MAILBOX=false "${compose[@]}" up -d --no-deps admin
        "${compose[@]}" exec -T smtp postconf -P "$service=permit_mynetworks,reject"
        "${compose[@]}" exec -T smtp postfix reload
        "${compose[@]}" exec -T smtp postqueue -f
        "${compose[@]}" run --rm --no-deps check drain
    fi
    "${compose[@]}" down -v
done
