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
kind load docker-image --name "$name" "forms-check/front:$name" mailu-forms45:local redis:7-alpine
openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj '/CN=mail.example.com' \
    -addext 'subjectAltName=DNS:mail.example.com' -keyout "$work/key" -out "$work/crt" 2>/dev/null
"${k[@]}" create secret tls mailu-certificates --cert="$work/crt" --key="$work/key"
echo redis://forms-store:6379 >"$work/store"
echo fixture-validation >"$work/validate"
echo fixture-submission >"$work/sendmail"
"${k[@]}" create secret generic forms-client --from-file=store="$work/store" \
    --from-file=validate="$work/validate" --from-file=sendmail="$work/sendmail" \
    --from-file=forms-key="$work/key" --from-file=forms-cert="$work/crt" --from-file=smtp-ca="$work/crt"
sed -e 's/auth.example.com/127.0.0.1:8443/' -e 's/^        requests_per_minute: 60/        requests_per_minute: 1/' optional/forms/examples/forms.yaml >"$work/forms.yaml"
"${k[@]}" create configmap forms-config --from-file="$work/forms.yaml"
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
        test "$(curl -s -o /dev/null -w "%{http_code}" -H "X-Forwarded-Proto: https" \
          -H "Origin: https://www.example.com" -H "Content-Type: application/json" \
          -H "Authorization: Bearer fixture" -d "{}" "$api/validate")" = 503'
done
# A failed issuer connection still spends one request. Once Redis starts,
# the next replica must see the first replica's charge.
"${k[@]}" run forms-store --image=redis:7-alpine --image-pull-policy=Never --labels=app=forms-store
python3 -c 'import yaml
for obj in yaml.safe_load_all(open("optional/forms/examples/resources.yaml")):
    if obj["kind"] in ("Service", "NetworkPolicy"):
        print(yaml.safe_dump(obj, explicit_start=True))' | "${k[@]}" apply -f -
"${k[@]}" wait --for=condition=Ready pod/forms-store --timeout=90s
set -- $pods
request_status() {
    "${k[@]}" exec "$1" -c front -- curl -s -o /dev/null -w "%{http_code}" \
        -H "X-Forwarded-Proto: https" -H "X-Forwarded-For: 192.0.2.1" \
        -H "Origin: https://www.example.com" -H "Content-Type: application/json" \
        -H "Authorization: Bearer fixture" -d "{}" http://127.0.0.1/forms/contact/api/v1/validate
}
for _ in {1..15}; do
    test "$(request_status "$1")" = 503
    if "${k[@]}" exec forms-store -- redis-cli EXISTS req:contact:validate:192.0.2.1 | grep -qx 1; then
        break
    fi
    sleep 1
done
test "$(request_status "$2")" = 429
echo 'Second front honored the shared limit'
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
