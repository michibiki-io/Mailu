"""Only install a validated, disjoint Forms location."""

import glob
import logging
import os
import re
import subprocess
import tempfile

from socrate import conf


def clear(args):
    args.update(FORMS_MAPS="", FORMS_LOCATION="", FORMS_FALLBACK="", FORMS_REDIRECT="$proxy_x_forwarded_proto")


def configure(args):
    clear(args)
    base = args["WEB_BASE_PATH"]
    suffix = os.environ.get("WEB_FORMS", "/forms")
    if not re.fullmatch(r"(/[a-zA-Z0-9_-]+)+", suffix):
        return
    mount = base + suffix
    reserved = ["/internal", "/health", "/webdav", "/autodiscover", "/mail/config-v1.1.xml",
                base + "/static", base + "/sso"]
    for key, default in (("WEB_ADMIN", "/admin"), ("WEB_WEBMAIL", "/webmail"), ("WEB_API", "/api")):
        path = (args.get(key) or base + default).rstrip("/")
        if path != base:
            reserved.append(path)
    if mount.lower().startswith("/mobileconfig"):
        return
    for path in reserved:
        a, b = mount.lower() + "/", path.lower() + "/"
        if a.startswith(b) or b.startswith(a):
            return
    args["FORMS_MOUNT"] = mount
    args["FORMS_ACTIVE"] = os.environ.get("FORMS_ENABLED", "").lower() == "true"
    args["FORMS_MAPS"] = conf.jinja("/conf/forms.maps", args)
    args["FORMS_REDIRECT"] = "$forms_redirect"
    if not args["FORMS_ACTIVE"]:
        args["FORMS_FALLBACK"] = f'if ($uri ~ "^{mount}(/|$)") {{ return 404; }}'
        return
    args["FORMS_TARGET"] = "forms-http" if os.getenv("FORMS_HTTP_HOST") == "forms-http" else "127.0.0.1"
    args["FORMS_LOCATION"] = conf.jinja("/conf/forms.location", args)


def render_nginx(args, destination):
    configure(args)
    template = "/conf/nginx.conf"
    if args["FORMS_LOCATION"] and glob.glob("/overrides/*.conf"):
        # nginx expands operator includes itself, including nested includes.
        # Only drop the Forms mount if the same config works without it.
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(destination)) as candidate:
            conf.jinja(template, args, candidate.name)
            command = ["nginx", "-t", "-q", "-c", candidate.name]
            if subprocess.run(command, capture_output=True).returncode:
                baseline = args.copy()
                clear(baseline)
                conf.jinja(template, baseline, candidate.name)
                if subprocess.run(command, capture_output=True).returncode == 0:
                    logging.warning("Forms mount conflicts with the existing nginx configuration; leaving it unregistered")
                    args = baseline
    conf.jinja(template, args, destination)
