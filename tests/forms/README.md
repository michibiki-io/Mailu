# Forms regression checks

Run these commands at the repository root. Use an isolated Docker daemon with the example subnets free. All fixtures use temporary credentials and synthetic mailboxes. No issuer or delivery credentials are needed.

```sh
python3 -m unittest discover tests/forms
python3 -m unittest discover tests/release
bash tests/forms/unit.sh
python3 tests/forms/render.py --compose-examples
node --check optional/forms/dev/app.js
docker build -t mailu-forms45:local optional/forms
```

The Compose render check uses the Docker Compose plugin. It also runs in CI and does not require Helm.

The Go suite starts an HTTPS test issuer, uses a dedicated Redis on a container-only loopback network and exercises the SMTP client against temporary STARTTLS peers. It covers status ordering, duplicate keys, replay across clients, reservation contention, uncertain replies, weighted quota, concurrency, IPv6 aggregation, sender checks and TLS failures. Use an empty disposable Redis when running Go tests directly. The shared-state tests skip without TEST_REDIS.

## Compose

Use the same local images as the existing image and forwarding tests. For a clean build set UPSTREAM_ADMIN_IMAGE to the matching upstream Admin asset image. The following builds target the local Docker engine.

```sh
export DOCKER_ORG=mailu-test DOCKER_PREFIX=mailu- MAILU_VERSION=local
export UPSTREAM_ADMIN_IMAGE=ghcr.io/mailu/admin:2024.06.80
docker buildx bake -f tests/build-ci.hcl --load \
  --set admin.contexts.base=target:base --set smtp.contexts.base=target:base \
  --set antispam.contexts.base=target:base front admin smtp antispam forms
export MAILU_FORWARD_ADMIN_IMAGE=mailu-test/mailu-admin:local
export MAILU_FORWARD_POSTFIX_IMAGE=mailu-test/mailu-postfix:local
export MAILU_FORWARD_RSPAMD_IMAGE=mailu-test/mailu-rspamd:local
export MAILU_FORMS_IMAGE=mailu-test/mailu-forms:local
bash tests/forms/smoke.sh
FORWARD_AS_MAILBOX=true bash tests/forms/smoke.sh
bash tests/forwarding/smoke.sh
```

The overlay reuses the forwarding test database seed and LMTP sink. It starts front before Forms to check runtime DNS and 503, then exercises HTTPS, spoofed headers, the Admin API, schema, authorization and keyed delivery. Check for one delivery per configured recipient, including a local alias and an external test recipient, and a 200 replay. A second SMTP client sends through its own tunnel to the external test relay. The probes cover missing and untrusted outer client certificates, inner STARTTLS with a mismatched name, rejected SMTP commands, and invalid sender addresses. The test also switches the outer receiver to a certificate signed by the same CA with a matching Common Name and no SAN. The sender must reject it and recover after the correct certificate is restored. The external termination cases model an overwriting proxy on the trusted fixture address. They use the real front HTTP listener with single and nested prefixes.

## Official chart 2.8.0

```sh
python3 tests/forms/render.py /path/to/mailu-2.8.0.tgz
bash tests/forms/kind.sh /path/to/mailu-2.8.0.tgz
```

This creates and deletes its own kind cluster. It uses the local mailu-forms45:local image built above and derives a test front from mailu-test/mailu-nginx:local. It selects the unmodified chart's front Deployment, Service, configuration, secrets and NetworkPolicies using Helm template. It reads the node Pod CIDR before rendering. Each replica should answer schema through nginx, reject validation with 503 when Redis is unavailable and stay Ready. After a disposable Redis starts, the first replica spends a request on a failed synthetic issuer connection and the second returns 429 for the same client. A deliberately missing sidecar with pull policy Never must stay unready. The default kind CNI does not enforce NetworkPolicy.

For full-stack validation use the resources and mode overlays in `optional/forms/examples` in a disposable namespace with a synthetic issuer and mailboxes. In tunnel mode verify the receiver Service selects Postfix Pods on 10465 and probe both listeners from outside their loopback namespaces. On a policy-enforcing CNI verify that a cross-namespace sender reaches the receiver only after its allow rule is applied. For direct mode, follow the closed-then-open procedure in the deployment guide and probe the Service and Pod IP from allowed and denied identities in both stages. Send through each actual front Pod with the same resolved client address and a fresh token each time. Confirm shared 429 counters, one delivery across a keyed replay and 409 for changed input. Restart one Pod and repeat. Remove the bounce mailbox after startup, verify the cached gate, then restart Forms and expect sendmail 503 while validate still works. Restore the mailbox and restart again. Repeat with the sender domain removed. Inspect the checked inboxes and the forwarding sink separately.

## Observed local results

* The Python mount, milter and release suites passed. The Go suite passed against isolated Redis. Docker produced amd64 and arm64 images. Only amd64 ran here.
* Compose using locally built Mailu images returned 413 for a 65,537-byte request. The first direct send and a fresh-token replay returned 200. The sink received one message per configured recipient, and the listener rejected plaintext submission. Focused Compose runs also covered external TLS termination and nested subpaths.
* The focused kind run returned schema on both Ready front Pods, 503 with no Redis and 429 on the second Pod after charging the first. A missing sidecar prevented readiness. An additional full chart installation with NetworkPolicy resources rendered used separate stores, sent through one front Pod and confirmed the result through the second using a fresh token. The changed-input replay returned 409. The Dovecot inbox contained one message with the configured From and Reply-To.
* NetworkPolicy enforcement and live mailbox removal and restoration require the full-stack procedure above. Issuer behavior was tested with synthetic providers.
