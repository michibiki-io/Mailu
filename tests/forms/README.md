# Forms regression checks

Run these commands at the repository root. Use an isolated Docker daemon with the example subnets free. All fixtures use temporary credentials and synthetic mailboxes.

```sh
python3 -m unittest discover tests/forms
python3 -m unittest discover tests/release
bash tests/forms/unit.sh
python3 tests/forms/render.py --compose-examples
node --check optional/forms/dev/app.js
docker build -t mailu-forms45:local optional/forms
```

The Compose render check uses the Docker Compose plugin. It also runs in CI and does not require Helm.

The Go suite uses a dedicated Redis on a container-only loopback network and temporary STARTTLS peers. It covers request validation, per-operation concurrency, per-form and global recipient quotas, Redis unavailability, keyed replay across replicas, reservation contention, uncertain replies, sender checks and TLS failures. Use an empty disposable Redis when running Go tests directly. The shared-state tests skip without TEST_REDIS.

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

The overlay reuses the forwarding test database seed and LMTP sink. It starts front before Forms to check runtime DNS and 503, then exercises HTTPS, spoofed headers, the Admin API, schema, input validation and keyed delivery. Check for one delivery per configured recipient, including a local alias and an external test recipient, and a 200 replay. A second SMTP client sends through its own tunnel to the external test relay. The probes cover missing and untrusted outer client certificates, inner STARTTLS with a mismatched name, rejected SMTP commands, and invalid sender addresses. The test also switches the outer receiver to a certificate signed by the same CA with a matching Common Name and no SAN. The sender must reject it and recover after the correct certificate is restored. The external termination cases model an overwriting proxy on the trusted fixture address. They use the real front HTTP listener with single and nested prefixes.

## Official chart 2.8.0

```sh
python3 tests/forms/render.py /path/to/mailu-2.8.0.tgz
bash tests/forms/kind.sh /path/to/mailu-2.8.0.tgz
```

This creates and deletes its own kind cluster. It uses the local mailu-forms45:local image built above and derives a test front from mailu-test/mailu-nginx:local. It selects the unmodified chart's front Deployment, Service, configuration, secrets and NetworkPolicies using Helm template. It reads the node Pod CIDR before rendering. Each replica should answer schema and validate both valid and invalid input through nginx while Redis is unavailable and stay Ready. A deliberately missing sidecar with pull policy Never must stay unready. The default kind CNI does not enforce NetworkPolicy.

For full-stack validation use the resources and mode overlays in `optional/forms/examples` in a disposable namespace with synthetic mailboxes. In tunnel mode verify the receiver Service selects Postfix Pods on 10465 and probe both listeners from outside their loopback namespaces. On a policy-enforcing CNI verify that a cross-namespace sender reaches the receiver only after its allow rule is applied. For direct mode, follow the closed-then-open procedure in the deployment guide and probe the Service and Pod IP from allowed and denied identities in both stages. Send through each front Pod. Confirm that per-form and global recipient quotas are shared, that repeating the same submission key delivers once, and that changing the input for that key returns 409. Restart one Pod and repeat. Remove the bounce mailbox after startup, verify the cached gate, then restart Forms and expect sendmail 503 while validate still works. Restore the mailbox and restart again. Repeat with the sender domain removed. Inspect the checked inboxes and the forwarding sink separately.
