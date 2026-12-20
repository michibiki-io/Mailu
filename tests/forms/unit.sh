#!/usr/bin/env bash
set -euo pipefail
cache=${FORMS_TEST_CACHE:-$(mktemp -d)}
server=$(docker run -d --rm --network none redis:7-alpine)
cleanup() {
    docker stop "$server" >/dev/null
    if [[ ! -v FORMS_TEST_CACHE ]]; then rm -rf "$cache"; fi
}
trap cleanup EXIT
go_container=(docker run --rm -u "$(id -u):$(id -g)" -v "$PWD/optional/forms:/src:ro" -w /src
    -v "$cache:/cache" -e HOME=/cache -e GOPATH=/cache/go -e GOFLAGS=-modcacherw)
"${go_container[@]}" golang:1.27.5-trixie go mod download
"${go_container[@]}" --network "container:$server" -e TEST_REDIS=redis://127.0.0.1:6379 \
    golang:1.27.5-trixie go test -count=1 ./...
