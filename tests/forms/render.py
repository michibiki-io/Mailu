"""Validate fixture overlays locally without contacting any cluster."""

import os
from pathlib import Path
import subprocess
import sys

import yaml

examples = Path("optional/forms/examples")
chart = sys.argv[1]
version = subprocess.check_output(["helm", "show", "chart", chart])
assert yaml.safe_load(version)["version"] == "2.8.0"
rendered = subprocess.check_output([
    "helm", "template", "mailu", chart, "-f", examples / "helm.yaml",
    "--set", "domain=example.com", "--set", "hostnames[0]=mail.example.com", "--set", "secretKey=test-only",
])
objects = {(obj["kind"], obj["metadata"]["name"]): obj
           for obj in yaml.safe_load_all(rendered) if obj}
for obj in yaml.safe_load_all((examples / "resources.yaml").read_text()):
    objects[obj["kind"], obj["metadata"]["name"]] = obj
front = objects["Deployment", "mailu-front"]["spec"]
assert front["replicas"] == 2
containers = {c["name"]: c for c in front["template"]["spec"]["containers"]}
sidecar = containers["forms"]
assert "readinessProbe" not in sidecar
assert sidecar["livenessProbe"]["exec"]["command"] == ["/forms", "health"]
assert {v["name"]: v["value"] for v in sidecar["env"]}["FORMS_BIND"] == "127.0.0.1"
for component in ("front", "admin", "postfix"):
    workload = objects["Deployment", "mailu-" + component]
    container = workload["spec"]["template"]["spec"]["containers"][0]
    assert {"name": "FORMS_ENABLED", "value": "true"} in container["env"]
postfix = objects["Service", "mailu-postfix"]["spec"]
smtp = objects["Service", "forms-smtp"]["spec"]
assert smtp["selector"] == postfix["selector"]
assert {p["port"] for p in postfix["ports"]} == {25, 465, 587, 10025}
assert smtp["ports"][0]["targetPort"] == 10028
scanner = objects["Deployment", "mailu-rspamd"]["spec"]["template"]["spec"]
assert {"name": "forms-rspamd-logging", "configMap": {"name": "forms-rspamd-logging"}} in scanner["volumes"]
assert any(m["mountPath"] == "/etc/rspamd/override.d/logging.inc" and m["readOnly"]
           for c in scanner["containers"] for m in c["volumeMounts"])
assert objects["NetworkPolicy", "mailu-allow-internal"]
ingress = objects["NetworkPolicy", "forms-store"]["spec"]["ingress"][0]
assert ingress["from"][0]["podSelector"]["matchLabels"] == front["selector"]["matchLabels"]
compose = subprocess.check_output([
    "docker", "compose", "-f", "-", "-f", examples / "compose.yaml", "config",
], input=b"services:\n  antispam:\n    image: ghcr.io/mailu/rspamd:2024.06.80\n",
    env=dict(os.environ, FORMS_DIR=str(examples.resolve()), DOMAIN="example.com", FORK_TAG="fixture"))
services = yaml.safe_load(compose)["services"]
assert {name for name, svc in services.items() if "forms_http" in svc["networks"]} == {"front", "forms"}
forms = services["forms"]
assert forms["networks"]["forms_http"]["ipv4_address"] == forms["environment"]["FORMS_BIND"]
assert all("ports" not in services[name] for name in ("smtp", "forms"))
assert "depends_on" not in services["front"]
assert {"source": "forms-rspamd-logging", "target": "/etc/rspamd/override.d/logging.inc"} in services["antispam"]["configs"]
