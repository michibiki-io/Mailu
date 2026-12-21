"""Validate fixture overlays locally without contacting any cluster."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from submission_render import cli, compose_check, kube_check, workload_specs

examples = Path("optional/forms/examples")
base = "/services/mail"


def rejected(check, fixture, *args, **kwargs):
    try:
        check(fixture, *args, **kwargs)
    except ValueError:
        return
    raise AssertionError("invalid Submission configuration passed preflight")


def compose_examples():
    with TemporaryDirectory() as directory:
        env_file = Path(directory) / "mailu.env"
        env_file.write_text(f"DOMAIN=example.com\nWEB_BASE_PATH={base}\nWORKLOAD_SUBMISSION_MODE=direct\n")
        compose_file = Path(directory) / "compose.yaml"
        compose_file.write_text(json.dumps({"services": {
            name: {"image": "fixture:" + name, "env_file": [str(env_file)]}
            for name in ("front", "admin", "webmail", "antispam", "smtp")
        }}))
        environment = dict(os.environ, FORMS_DIR=str(examples.resolve()), FORK_TAG="fixture", FORMS_ENABLED="true")
        environment.pop("WEB_BASE_PATH", None)
        command = ["docker", "compose", "--env-file", env_file, "--profile", "forms", "-f", compose_file, "-f", examples / "compose.yaml"]
        config_args = ["config", "--format", "json"]
        without_webmail = json.loads(subprocess.check_output(command + config_args, env=environment))["services"]
        assert without_webmail["webmail"]["image"] == "fixture:webmail"
        command.extend(["-f", examples / "compose-webmail.yaml", *config_args])
        compose = json.loads(subprocess.check_output(command, env=environment))
        overridden = json.loads(subprocess.check_output(
            command, env=dict(environment, WEB_BASE_PATH="/alternate")))["services"]
        assert all(overridden[name]["environment"]["WEB_BASE_PATH"] == "/alternate"
                   for name in ("front", "forms", "admin", "webmail"))
    services = compose["services"]
    assert {name for name, svc in services.items() if "forms_http" in svc["networks"]} == {"front", "forms"}
    forms = services["forms"]
    compose_check(compose)
    assert all(services[name]["environment"]["WEB_BASE_PATH"] == base for name in ("front", "forms", "admin", "webmail"))
    assert forms["networks"]["forms_http"]["ipv4_address"] == forms["environment"]["FORMS_BIND"]
    assert all("ports" not in services[name] for name in ("smtp", "forms"))
    assert "depends_on" not in services["front"]
    assert {"source": "forms-rspamd-logging", "target": "/etc/rspamd/override.d/logging.inc"} in services["antispam"]["configs"]

    with TemporaryDirectory() as directory:
        compose_file = Path(directory) / "compose.yaml"
        compose_file.write_text("services:\n  antispam:\n    image: fixture:antispam\n")
        command = ["docker", "compose", "-f", compose_file, "-f", examples / "compose.yaml",
                   "-f", examples / "compose.tunnel.yaml"]
        with_forms = json.loads(subprocess.check_output(
            command + ["--profile", "forms", *config_args], env=dict(environment, DOMAIN="example.com", WORKLOAD_SUBMISSION_MODE="tunnel")))
        compose_check(with_forms)
        config = with_forms["services"]["postfix-tunnel"]["configs"][0]
        target = config["target"]
        config["target"] = target + '"'
        rejected(compose_check, with_forms)
        config["target"] = target
        args = with_forms["services"]["forms-tunnel"]["command"]
        verification = next(arg for arg in args if arg.startswith("--verify-dns="))
        args.remove(verification)
        rejected(compose_check, with_forms)
        args.append(verification)
        without_forms = json.loads(subprocess.check_output(
            command + config_args, env=dict(environment, DOMAIN="example.com", FORMS_ENABLED="false", WORKLOAD_SUBMISSION_MODE="tunnel")))
        compose_check(without_forms)
        with_forms["services"]["smtp"]["environment"]["WORKLOAD_SUBMISSION_MODE"] = "direct"
        rejected(compose_check, with_forms)


if sys.argv[1] == "--compose-examples":
    compose_examples()
    sys.exit()
if sys.argv[1].startswith("--"):
    cli()
    sys.exit()

import yaml

chart = sys.argv[1]
version = subprocess.check_output(["helm", "show", "chart", chart])
assert yaml.safe_load(version)["version"] == "2.8.0"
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
    assert {"name": "WORKLOAD_SUBMISSION_ENABLED", "value": "false"} in container["env"]
assert {p["port"] for p in postfix["ports"]} == {25, 465, 587, 10025}
kube_check(list(objects.values()))
scanner = objects["Deployment", "mailu-rspamd"]["spec"]["template"]["spec"]
assert {"name": "forms-rspamd-logging", "configMap": {"name": "forms-rspamd-logging"}} in scanner["volumes"]
assert any(m["mountPath"] == "/etc/rspamd/override.d/logging.inc" and m["readOnly"]
           for c in scanner["containers"] for m in c["volumeMounts"])
assert objects["NetworkPolicy", "mailu-allow-internal"]
ingress = objects["NetworkPolicy", "forms-store"]["spec"]["ingress"][0]
assert ingress["from"][0]["podSelector"]["matchLabels"] == front["selector"]["matchLabels"]


def helm_fixture(mode, *files):
    result = subprocess.check_output([
        "helm", "template", "mailu", chart, "--namespace", "mailu",
        "-f", examples / "helm.yaml", "-f", examples / f"values-{mode}.yaml",
        "--set", "domain=example.com", "--set", "hostnames[0]=mail.example.com", "--set", "secretKey=test-only",
    ])
    objects = [obj for obj in yaml.safe_load_all(result) if obj]
    for name in files:
        objects.extend(obj for obj in yaml.safe_load_all((examples / name).read_text()) if obj)
    for obj in objects:
        if obj["kind"] == "Deployment" and obj["metadata"]["name"] == "mailu-front":
            obj["spec"]["template"]["spec"]["serviceAccountName"] = "mailu-front"
    return objects


closed = helm_fixture("direct", "direct.yaml", "cilium-submission.yaml")
opened = closed + [yaml.safe_load((examples / "direct-permit.yaml").read_text())]
kube_check(closed, "cilium", direct_closed=True)
kube_check(opened, "cilium")
for stage, is_closed in ((closed, True), (opened, False)):
    rejected(kube_check, stage, direct_closed=is_closed)
    without_policy = [obj for obj in stage if obj["kind"] != "CiliumNetworkPolicy"]
    rejected(kube_check, without_policy, "cilium", direct_closed=is_closed)
    kube_check(without_policy, "external", direct_closed=is_closed)
    front_pod = next(pod for obj, _, pod in workload_specs(stage) if obj["name"] == "mailu-front")
    front_pod["hostNetwork"] = True
    rejected(kube_check, stage, "cilium", direct_closed=is_closed)
    rejected(kube_check, without_policy, "external", direct_closed=is_closed)
    del front_pod["hostNetwork"]
rejected(kube_check, closed, "cilium")
rejected(kube_check, opened, "cilium", direct_closed=True)
tunnel = helm_fixture("tunnel", "tunnel.yaml")
kube_check(tunnel)
front = next(obj for obj in tunnel if obj["kind"] == "Deployment" and obj["metadata"]["name"] == "mailu-front")
sender = next(c for c in front["spec"]["template"]["spec"]["containers"] if c["name"] == "forms-tunnel")
verification = next(arg for arg in sender["args"] if arg.startswith("--verify-dns="))
sender["args"].remove(verification)
rejected(kube_check, tunnel)
sender["args"].append(verification)
for component in ("front", "postfix"):
    pod = next(obj for obj in tunnel if obj["kind"] == "Deployment"
               and obj["metadata"]["name"] == f"mailu-{component}")["spec"]["template"]["spec"]
    pod["hostNetwork"] = True
    rejected(kube_check, tunnel)
    del pod["hostNetwork"]

compose_examples()
