"""Validate fixture overlays locally without contacting any cluster."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import yaml

examples = Path("optional/forms/examples")
chart = sys.argv[1]
version = subprocess.check_output(["helm", "show", "chart", chart])
assert yaml.safe_load(version)["version"] == "2.8.0"
base = "/services/mail"
with TemporaryDirectory() as directory:
    values = Path(directory) / "values.yaml"
    values.write_text((examples / "helm.yaml").read_text().replace('value: ""', f'value: {base}', 1))
    rendered = subprocess.check_output([
        "helm", "template", "mailu", chart, "-f", values, "--set", "webmail.enabled=true",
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
web_path = {"name": "WEB_BASE_PATH", "value": base}
assert web_path in sidecar["env"]
for component in ("front", "admin", "webmail"):
    workload = objects["Deployment", "mailu-" + component]
    assert web_path in workload["spec"]["template"]["spec"]["containers"][0]["env"]
for component in ("front", "admin"):
    workload = objects["Deployment", "mailu-" + component]
    container = workload["spec"]["template"]["spec"]["containers"][0]
    assert {"name": "FORMS_ENABLED", "value": "true"} in container["env"]
postfix = objects["Service", "mailu-postfix"]["spec"]
for component in ("admin", "postfix"):
    workload = objects["Deployment", "mailu-" + component]
    container = workload["spec"]["template"]["spec"]["containers"][0]
    assert {"name": "WORKLOAD_SUBMISSION_ENABLED", "value": "true"} in container["env"]
smtp = objects["Service", "workload-smtp"]["spec"]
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
with TemporaryDirectory() as directory:
    env_file = Path(directory) / "mailu.env"
    env_file.write_text(f"DOMAIN=example.com\nWEB_BASE_PATH={base}\nWORKLOAD_SUBMISSION_MODE=cilium\n")
    compose_file = Path(directory) / "compose.yaml"
    compose_file.write_text(yaml.safe_dump({"services": {
        name: {"image": "fixture:" + name, "env_file": [str(env_file)]}
        for name in ("front", "admin", "webmail", "antispam", "smtp", "forms")
    }}))
    environment = dict(os.environ, FORMS_DIR=str(examples.resolve()), FORK_TAG="fixture")
    environment.pop("WEB_BASE_PATH", None)
    command = ["docker", "compose", "--env-file", env_file, "-f", compose_file, "-f", examples / "compose.yaml"]
    without_webmail = yaml.safe_load(subprocess.check_output(command + ["config"], env=environment))["services"]
    assert without_webmail["webmail"]["image"] == "fixture:webmail"
    command.extend(["-f", examples / "compose-webmail.yaml", "config"])
    compose = subprocess.check_output(command, env=environment)
    overridden = yaml.safe_load(subprocess.check_output(
        command, env=dict(environment, WEB_BASE_PATH="/alternate")))["services"]
    assert all(overridden[name]["environment"]["WEB_BASE_PATH"] == "/alternate"
               for name in ("front", "forms", "admin", "webmail"))
services = yaml.safe_load(compose)["services"]
assert {name for name, svc in services.items() if "forms_http" in svc["networks"]} == {"front", "forms"}
forms = services["forms"]
assert all(services[name]["environment"]["WORKLOAD_SUBMISSION_MODE"] == "mtls" for name in ("smtp", "forms"))
assert all(services[name]["environment"]["WEB_BASE_PATH"] == base for name in ("front", "forms", "admin", "webmail"))
assert forms["networks"]["forms_http"]["ipv4_address"] == forms["environment"]["FORMS_BIND"]
assert all("ports" not in services[name] for name in ("smtp", "forms"))
assert "depends_on" not in services["front"]
assert {"source": "forms-rspamd-logging", "target": "/etc/rspamd/override.d/logging.inc"} in services["antispam"]["configs"]
