"""Check rendered Submission configuration without contacting a cluster."""

import argparse
from collections import defaultdict
from pathlib import Path
import sys

ENABLED = "WORKLOAD_SUBMISSION_ENABLED"
MODE = "WORKLOAD_SUBMISSION_MODE"
PERMIT = "/etc/mailu/workload-submission"
NAMESPACE = "io.kubernetes.pod.namespace"
ACCOUNT = "io.cilium.k8s.policy.serviceaccount"
NODE_ENTITIES = {"host", "remote-node", "kube-apiserver", "world", "unmanaged", "health", "ingress", "init"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def enabled(env, flag=ENABLED):
    return str(env.get(flag, "false")).lower() == "true"


def sender_check(args):
    target = next((arg.removeprefix("--target=") for arg in args if arg.startswith("--target=")), "")
    host, separator, port = target.partition(":")
    require(args[:1] == ["client"] and "--listen=127.0.0.1:10028" in args
            and "--skip-resolve" in args
            and host and separator and port == "10465"
            and [arg for arg in args if arg.startswith("--verify-dns=")] == [f"--verify-dns={host}"],
            "sender tunnel must resolve its target on connection and verify its DNS SAN")


def compose_check(model):
    services = model["services"]
    smtp = services["smtp"]
    front_env = services["front"].get("environment", {})
    smtp_env = smtp.get("environment", {})
    active = enabled(smtp_env)
    forms = services.get("forms")
    admin_env = services["admin"].get("environment", {})
    require(active == enabled(admin_env), "Admin and Postfix Submission flags differ")
    require(enabled(front_env, "FORMS_ENABLED") == bool(forms) == enabled(admin_env, "FORMS_ENABLED"),
            "Compose Forms profile and enablement differ")
    if forms:
        env = forms.get("environment", {})
        require(active == enabled(env) and enabled(env, "FORMS_ENABLED"), "Forms and Postfix flags differ")
        require(env.get("FORMS_SMTP_HOST") == "workload-smtp", "invalid Compose SMTP host")
        for mapping in forms.get("extra_hosts", []):
            if mapping in ("workload-smtp=127.0.0.1", "workload-smtp:127.0.0.1"):
                break
        else:
            require(False, "Compose Forms must resolve workload-smtp to its loopback")
    tunnel_names = {name for name, service in services.items()
                    if any(image in service.get("image", "") for image in ("stunnel", "ghostunnel"))
                    or "tunnel" in name}
    require(active == bool(tunnel_names), "Compose tunnel services disagree with Submission enablement")
    for name, service in services.items():
        require(all(port.get("target") not in (10028, 10465, 18080) for port in service.get("ports", [])),
                f"{name} publishes a private listener")
        require(all(mount.get("target") != PERMIT for mount in service.get("volumes", []) if isinstance(mount, dict)),
                "Compose must not mount the direct permission")
    if not active:
        return
    require(smtp_env.get(MODE, "tunnel") == "tunnel", "Compose supports only tunnel mode")
    require("postfix-tunnel" in tunnel_names, "Compose is missing its receiver tunnel")
    require(bool(forms) == ("forms-tunnel" in tunnel_names), "Compose is missing its Forms sender or Forms is disabled")
    for name in sorted(tunnel_names):
        service = services[name]
        owner = service.get("network_mode", "").removeprefix("service:")
        require(service.get("network_mode") == f"service:{owner}" and owner in services,
                f"{name} must share a Compose workload namespace")
        expected = {"postfix-tunnel": "smtp", "forms-tunnel": "forms"}
        require(name not in expected or owner == expected[name], f"{name} has the wrong namespace owner")
        require(not services[owner].get("network_mode"), f"{owner} must have a private network namespace")
        command = service.get("command", [])
        image = service.get("image", "")
        if name == "postfix-tunnel":
            require("stunnel" in image and len(command) == 1 and any(
                config.get("target") == command[0] and config.get("source") in model.get("configs", {})
                for config in service.get("configs", []) if isinstance(config, dict)
            ), "receiver tunnel does not mount its stunnel configuration")
        else:
            require("ghostunnel" in image, f"{name} must verify the receiver's DNS SAN")
            sender_check(command)
        require(len(service.get("secrets", [])) == 3, f"{name} is missing its tunnel credentials")
    require({key.get("target") for key in smtp.get("secrets", [])}
            >= {"/submission/server.pem", "/submission/server.key"}, "Postfix server credentials absent")


def workload_specs(objects):
    for obj in objects:
        kind, spec = obj["kind"], obj.get("spec", {})
        if kind == "Pod":
            yield obj["metadata"], obj["metadata"], spec
        elif kind in {"Deployment", "StatefulSet", "DaemonSet", "Job"}:
            template = spec["template"]
            yield obj["metadata"], template["metadata"], template["spec"]


def env_for(container):
    return {entry["name"]: entry.get("value") for entry in container.get("env", [])}


def port_rule(rule):
    return [(str(port.get("port")), port.get("protocol", "TCP"))
            for group in rule.get("toPorts", []) for port in group["ports"]]


def cilium_check(policy, metadata, labels, front_account):
    require(policy["metadata"].get("namespace", "default") == metadata.get("namespace", "default"),
            "Cilium policy is in the wrong namespace")
    spec = policy["spec"]
    selector = spec["endpointSelector"].get("matchLabels", {})
    require(selector and all(labels.get(k) == v for k, v in selector.items())
            and selector.get("app.kubernetes.io/component") == "postfix"
            and selector.get("app.kubernetes.io/instance") == labels.get("app.kubernetes.io/instance"),
            "Cilium policy must select the rendered Postfix release")
    require(spec.get("enableDefaultDeny", {}).get("ingress") is False,
            "Cilium policy cannot change unrelated ingress defaults")
    allow = defaultdict(set)
    for rule in spec["ingress"]:
        require(port_rule(rule) == [("10028", "TCP")], "Cilium allowance must be limited to TCP 10028")
        require(set(rule) == {"fromEndpoints", "toPorts"}, "Cilium allowance must identify endpoints")
        for endpoint in rule["fromEndpoints"]:
            match = endpoint["matchLabels"]
            require(set(match) == {NAMESPACE, ACCOUNT} and set(endpoint) == {"matchLabels"},
                    "Cilium must permit explicit namespace and ServiceAccount pairs")
            allow[match[NAMESPACE]].add(match[ACCOUNT])
    if front_account is not None:
        require(front_account in allow[metadata.get("namespace", "default")],
                "Cilium policy omits the Forms Pod ServiceAccount")
    deny_accounts = {}
    deny_namespaces = None
    deny_entities = set()
    for rule in spec["ingressDeny"]:
        require(port_rule(rule) == [("10028", "TCP")], "Cilium denial must be limited to TCP 10028")
        deny_entities.update(rule.get("fromEntities", []))
        for endpoint in rule.get("fromEndpoints", []):
            terms = endpoint["matchExpressions"]
            require(len(terms) == 1 and terms[0]["operator"] == "NotIn", "invalid denial complement")
            term = terms[0]
            match = endpoint.get("matchLabels", {})
            if term["key"] == NAMESPACE and not match:
                deny_namespaces = set(term["values"])
            else:
                require(term["key"] == ACCOUNT and set(match) == {NAMESPACE}, "invalid account denial")
                deny_accounts[match[NAMESPACE]] = set(term["values"])
    require(bool(allow) and deny_namespaces == set(allow) and deny_accounts == dict(allow),
            "Cilium allow and deny identities do not match")
    require(deny_entities >= NODE_ENTITIES, "Cilium node or unmanaged identity deny is missing")


def kube_check(objects, admission=None, direct_closed=False):
    specs = list(workload_specs(objects))
    targets = {meta["labels"]["app.kubernetes.io/component"]: (obj, meta, pod)
               for obj, meta, pod in specs
               if meta.get("labels", {}).get("app.kubernetes.io/component") in {"front", "admin", "postfix"}}
    _, _, front = targets["front"]
    _, _, admin = targets["admin"]
    smtp_meta, metadata, smtp = targets["postfix"]
    front_env, admin_env, smtp_env = (env_for(spec["containers"][0]) for spec in (front, admin, smtp))
    active = enabled(smtp_env)
    require(active == enabled(admin_env), "Admin and Postfix Submission flags differ")
    forms = [c for c in front["containers"] if c["name"] == "forms"]
    require(bool(forms) == enabled(front_env, "FORMS_ENABLED") == enabled(admin_env, "FORMS_ENABLED"),
            "Helm Forms sidecar and enablement differ")
    if forms:
        require(enabled(env_for(forms[0])) == active, "Forms and Postfix Submission flags differ")
    services = [o for o in objects if o["kind"] == "Service" and
                any(p["port"] in (10028, 10465) or p.get("targetPort") in (10028, 10465) for p in o["spec"]["ports"])]
    permit_maps = [o for o in objects if o["kind"] == "ConfigMap" and "allow-direct" in o.get("data", {})]
    permits = []
    for _, _, pod in specs:
        for container in pod["containers"]:
            require(all(p.get("hostPort") not in (10028, 10465, 18080) for p in container.get("ports", [])),
                    "a private port is published on the host")
            for mount in container.get("volumeMounts", []):
                if mount["mountPath"] == PERMIT or mount["mountPath"].startswith(PERMIT + "/"):
                    permits.append((pod, container, mount))
    tunnels = [(pod, c) for _, _, pod in specs for c in pod["containers"]
               if any(image in c.get("image", "") for image in ("stunnel", "ghostunnel"))]
    require(not (permits or permit_maps) or active, "disabled Submission must not mount direct permission")
    require(active == bool(services), "private Service and Submission enablement differ")
    if not active:
        require(not direct_closed and admission is None, "direct options apply only to direct mode")
        require(not tunnels, "disabled Submission has a tunnel")
        return
    require(not smtp.get("hostNetwork"), "Postfix must have a private Pod network")
    require(not forms or not front.get("hostNetwork"), "Forms must have a private Pod network")
    mode = smtp_env.get(MODE, "tunnel")
    require(mode in {"tunnel", "direct"}, f"unknown Submission mode {mode}")
    service_name, port = ("workload-smtp-tunnel", 10465) if mode == "tunnel" else ("workload-smtp", 10028)
    require(len(services) == 1, "exactly one private Submission Service is required")
    service = services[0]["spec"]
    require(services[0]["metadata"]["name"] == service_name
            and services[0]["metadata"].get("namespace", "default") == smtp_meta.get("namespace", "default")
            and service.get("type", "ClusterIP") == "ClusterIP"
            and not service.get("externalIPs")
            and len(service["ports"]) == 1 and service["ports"][0]["port"] == port
            and service["ports"][0].get("targetPort", port) == port,
            "wrong shared Submission Service or port")
    selector = service.get("selector", {})
    require(selector and all(metadata["labels"].get(k) == v for k, v in selector.items())
            and selector.get("app.kubernetes.io/component") == "postfix", "Service does not select Postfix")
    mounts = smtp["containers"][0].get("volumeMounts", [])
    require(any(m["mountPath"] == "/submission" and m.get("readOnly") for m in mounts),
            "Postfix server credentials absent")
    if mode == "tunnel":
        require(not direct_closed and admission is None, "direct options apply only to direct mode")
        require(not permits and not permit_maps, "tunnel must not mount direct permission")
        require(sum(p is smtp and c["name"] == "postfix-tunnel" for p, c in tunnels) == 1,
                "Helm is missing the receiver tunnel")
        require(bool(forms) == any(p is front and c["name"] == "forms-tunnel" for p, c in tunnels),
                "Helm is missing the Forms sender or Forms is disabled")
        for pod, tunnel in tunnels:
            require(not pod.get("hostNetwork"), "a tunnel must have a private Pod network")
            paths = {m["mountPath"] for m in tunnel.get("volumeMounts", []) if m.get("readOnly")}
            required_paths = {"/etc/mailu/submission-tls"}
            image = tunnel.get("image", "")
            if pod is smtp and tunnel["name"] == "postfix-tunnel":
                require("stunnel" in image, "receiver tunnel must use stunnel")
                required_paths.add("/etc/stunnel")
            else:
                require("ghostunnel" in image, "sender tunnel must verify the receiver's DNS SAN")
                sender_check(tunnel.get("args", []))
            require(paths >= required_paths, "tunnel configuration or credentials absent")
        if forms:
            require(any(h["ip"] == "127.0.0.1" and "workload-smtp" in h["hostnames"] for h in front.get("hostAliases", [])),
                    "Forms must resolve SMTP to its local tunnel")
        return
    require(not tunnels, "direct cannot run a tunnel")
    require(len(permits) == 1 and len(permit_maps) == (0 if direct_closed else 1),
            "direct requires one optional permit mount, without a ConfigMap only during closed staging")
    pod, container, mount = permits[0]
    require(pod is smtp and container is smtp["containers"][0]
            and mount["mountPath"] == PERMIT and mount.get("readOnly"), "direct permission mount is invalid")
    permit_source = next((v.get("configMap", {}) for v in smtp["volumes"] if v["name"] == mount["name"]), {})
    require(permit_source.get("optional") is True and permit_source.get("name") == "submission-permit"
            and not mount.get("subPath"), "direct permission mount must use the optional ConfigMap directory")
    if not direct_closed:
        permit = permit_maps[0]
        require(permit["metadata"]["name"] == permit_source["name"]
                and permit["metadata"].get("namespace", "default") == smtp_meta.get("namespace", "default")
                and permit["data"]["allow-direct"].removesuffix("\n") == "allow-direct=true",
                "direct permission ConfigMap is invalid")
    require(admission in {"cilium", "external"}, "direct requires explicit --admission cilium or external")
    if admission == "cilium":
        policies = [o for o in objects if o["kind"] == "CiliumNetworkPolicy" and o["metadata"]["name"] == "workload-submission"]
        require(len(policies) == 1, "direct requires the Cilium policy or explicit external admission")
        cilium_check(policies[0], smtp_meta, metadata["labels"], front.get("serviceAccountName", "default") if forms else None)


def cli():
    import yaml

    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--compose", type=Path)
    modes.add_argument("--kubernetes", type=Path, nargs="+")
    parser.add_argument("--direct-closed", action="store_true", help="validate direct before applying the permit")
    parser.add_argument("--admission", choices=("cilium", "external"),
                        help="select the admission provider for direct mode")
    args = parser.parse_args()
    try:
        if args.compose:
            require(not args.direct_closed and args.admission is None, "direct flags apply only to Kubernetes")
            compose_check(yaml.safe_load(args.compose.read_text()))
        else:
            objects = [value for p in args.kubernetes for value in yaml.safe_load_all(p.read_text()) if value]
            kube_check(objects, args.admission, args.direct_closed)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OSError, yaml.YAMLError) as error:
        sys.exit(f"Invalid Submission deployment: {error}")
