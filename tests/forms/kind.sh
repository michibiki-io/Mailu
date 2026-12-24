#!/usr/bin/env bash
# Exercise the chart's front Deployment in a disposable kind cluster.
set -euo pipefail
chart=${1:?supply mailu-2.8.0.tgz}
helm show chart "$chart" | grep -qx 'version: 2.8.0'
work=$(mktemp -d)
name=forms-front-$$
export KUBECONFIG=$work/kubeconfig
cleanup() {
    if (( $? )); then
        kubectl --kubeconfig "$KUBECONFIG" get pods || true
        kubectl --kubeconfig "$KUBECONFIG" logs deployment/mailu-front -c front --tail=15 || true
        kubectl --kubeconfig "$KUBECONFIG" logs deployment/mailu-front -c forms --tail=15 || true
    fi
    kind delete cluster --name "$name" || kind delete cluster --name "$name"
    rm -rf "$work"
}
trap cleanup EXIT
kind create cluster --name "$name" --image kindest/node:v1.35.0 --kubeconfig "$KUBECONFIG" --wait 120s
k=(kubectl --kubeconfig "$KUBECONFIG" --context "kind-$name")
cidr=$("${k[@]}" get node -o jsonpath='{.items[0].spec.podCIDR}')
test -n "$cidr"
docker build -t "forms-check/front:$name" -f - core/nginx <<'DOCKER'
FROM mailu-test/mailu-nginx:local
COPY conf /conf/
COPY config.py forms.py /
DOCKER
kind load docker-image --name "$name" "forms-check/front:$name" mailu-forms45:local
openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj '/CN=mail.example.com' \
    -addext 'subjectAltName=DNS:mail.example.com' -keyout "$work/key" -out "$work/crt" 2>/dev/null
"${k[@]}" create secret tls mailu-certificates --cert="$work/crt" --key="$work/key"
echo redis://forms-store:6379 >"$work/store"
"${k[@]}" create secret generic forms-client --from-file=store="$work/store" \
    --from-file=smtp-ca="$work/crt"
"${k[@]}" create configmap forms-config --from-file=optional/forms/examples/forms.yaml
python3 - "$name" >"$work/values.yaml" <<'PY'
import sys, yaml
values = yaml.safe_load(open("optional/forms/examples/helm.yaml"))
front = values["front"]
front["image"] = dict(repository="forms-check/front", tag=sys.argv[1], pullPolicy="Never")
front["extraEnvVars"].append(dict(name="REAL_IP_FROM", value="127.0.0.1"))
forms = front["extraContainers"][0]
forms.update(image="mailu-forms45:local", imagePullPolicy="Never")
for env in forms["env"]:
    if env["name"] == "FORMS_ADMIN_URL":
        env["value"] = "http://127.0.0.1:8080"
yaml.safe_dump(values, sys.stdout)
PY
helm template mailu "$chart" -f "$work/values.yaml" --set "subnet=$cidr" --set imageRegistry=docker.io \
    --set domain=example.com --set 'hostnames[0]=mail.example.com' --set secretKey=fixture-only \
    --show-only templates/front/deployment.yaml --show-only templates/front/service.yaml \
    --show-only templates/secret-key-secret.yaml --show-only templates/webmail/secret.yaml \
    --show-only templates/envvars-configmap.yaml --show-only templates/network-policies/default-deny.yaml \
    --show-only templates/network-policies/allow-egress-all.yaml --show-only templates/network-policies/allow-internal.yaml \
    --show-only templates/network-policies/allow-front.yaml | "${k[@]}" apply -f -
"${k[@]}" rollout status deployment/mailu-front --timeout=120s
pods=$("${k[@]}" get pods -l app.kubernetes.io/component=front -o name)
test "$(wc -l <<<"$pods")" = 2
for pod in $pods; do
    "${k[@]}" exec "$pod" -c forms -- /forms health
    "${k[@]}" exec "$pod" -c front -- sh -ec '
        api=http://127.0.0.1/forms/contact/api/v1
        curl -fsS -H "X-Forwarded-Proto: https" "$api/schema" | grep apiBasePath
        curl -fsS -H "X-Forwarded-Proto: https" -H "Origin: https://www.example.com" \
          -H "Content-Type: application/json" -d "{\"email\":\"guest@example.org\",\"message\":\"Hello\"}" \
          "$api/validate" | grep -F "\"status\":\"Ok\""
        test "$(curl -s -o /dev/null -w "%{http_code}" -H "X-Forwarded-Proto: https" \
          -H "Origin: https://www.example.com" -H "Content-Type: application/json" \
          -d "{}" "$api/validate")" = 400'
done
"${k[@]}" set image deployment/mailu-front forms=missing-sidecar:fixture
for _ in {1..30}; do
    if "${k[@]}" get pods -o json | python3 -c '
import json, sys
pods = json.load(sys.stdin)["items"]
failed = any(any(c.get("state", {}).get("waiting", {}).get("reason") == "ErrImageNeverPull"
                 for c in p["status"].get("containerStatuses", []))
             and any(c["type"] == "Ready" and c["status"] == "False" for c in p["status"]["conditions"]) for p in pods)
sys.exit(0 if failed else 1)'; then
        echo 'Missing sidecar prevented readiness'
        exit 0
    fi
    sleep 2
done
exit 1
