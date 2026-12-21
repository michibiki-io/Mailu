"""Only install a validated, disjoint Forms location."""

import glob
import logging
import os
import re
import subprocess
import tempfile

from socrate import conf


nginx_token = re.compile(
    r"""#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{};]|(?:\\.|\$\{[A-Za-z0-9_]+\}|[^\s{};\\])+"""
)


def clear(args):
    args.update(FORMS_MAPS="", FORMS_LOCATION="", FORMS_FALLBACK="", FORMS_HTTP_FALLBACK="",
                FORMS_REDIRECT="$proxy_x_forwarded_proto")


def fallback(args):
    args["FORMS_FALLBACK"] = f'if ($uri ~ "^{args["FORMS_MOUNT"]}(/|$)") {{ return 404; }}'


def unregister(args):
    # Keep the HTTP redirect server's existing path to custom HTTPS routes.
    clear(args)
    fallback(args)


def overlaps(mount, path):
    mount = mount.lower().rstrip("/") + "/"
    path = path.lower().rstrip("/") + "/"
    return mount.startswith(path) or path.startswith(mount)


def regex_prefix(pattern):
    """Return a mandatory path prefix, or None when disjointness is unknown."""
    prefix = re.match(r"^\^((?:[A-Za-z0-9_/-]|\\[^A-Za-z0-9])*)", pattern)
    if not prefix:
        return None
    depth = 0
    for match in re.finditer(r"\\.|\[(?:\\.|[^\]\\])*\]|[()|]", pattern):
        token = match[0]
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif token == "|" and depth == 0:
            return None
    literals = re.findall(r"\\.|.", prefix[1])
    if pattern[prefix.end():prefix.end() + 1] in {"?", "*", "{"}:
        literals = literals[:-1]
    path = "".join(part.removeprefix("\\") for part in literals)
    return path if path.startswith("/") else None


def nginx_directives(text):
    """Separate directives without treating a URL fragment as a comment."""
    directive = []
    end = 0
    for match in nginx_token.finditer(text):
        if text[end:match.start()].strip():
            raise ValueError("unrecognized nginx token")
        end = match.end()
        token = match[0]
        if token.startswith("#"):
            continue
        if token in {"{", "}", ";"}:
            if directive:
                yield directive
            directive = []
        else:
            directive.append(token[1:-1] if token[0] in "'\"" else token)
    if directive or text[end:].strip():
        raise ValueError("unfinished nginx directive")


def override_locations(files, config_directory):
    """Yield existing paths, with None marking a location of unknown scope."""
    pending, seen = list(files), set()
    while pending:
        path = os.path.realpath(pending.pop())
        if path in seen:
            continue
        seen.add(path)
        try:
            with open(path, encoding="utf-8") as stream:
                for directive in nginx_directives(stream.read()):
                    if len(directive) == 2 and directive[0] == "include":
                        pending.extend(glob.glob(os.path.join(config_directory, directive[1])))
                    elif directive and directive[0] == "location":
                        parts = directive[1:]
                        if len(parts) == 2 and parts[0] in ("~", "~*"):
                            yield regex_prefix(parts[1]), "regex"
                        elif len(parts) == 1 and parts[0].startswith("~"):
                            yield regex_prefix(parts[0].removeprefix("~").removeprefix("*")), "regex"
                        elif len(parts) in (1, 2) and parts[-1].startswith("/"):
                            yield parts[-1], "exact" if parts[0] == "=" else "prefix"
                        elif not (len(parts) == 1 and parts[0].startswith("@")):
                            yield None, "unknown"
        except (OSError, UnicodeError, ValueError):
            # nginx still owns validation of the operator configuration.
            yield None, "unknown"


def configure(args):
    clear(args)
    base = args["WEB_BASE_PATH"]
    suffix = os.environ.get("WEB_FORMS", "/forms")
    active = os.environ.get("FORMS_ENABLED", "").lower() == "true"
    if not re.fullmatch(r"(/[a-zA-Z0-9_-]+)+", suffix):
        if active:
            logging.warning("Invalid Forms mount path; leaving it unregistered")
        return
    mount = base + suffix
    reserved = ["/internal", "/health", "/webdav", "/autodiscover", "/mail/config-v1.1.xml",
                base + "/static", base + "/sso"]
    for key, default in (("WEB_ADMIN", "/admin"), ("WEB_WEBMAIL", "/webmail"), ("WEB_API", "/api")):
        path = (args.get(key) or base + default).rstrip("/")
        if path != base:
            reserved.append(path)
    if mount.lower().startswith("/mobileconfig") or any(overlaps(mount, path) for path in reserved):
        if active:
            logging.warning("Forms mount overlaps a reserved Mailu location; leaving it unregistered")
        return
    args["FORMS_MOUNT"] = mount
    args["FORMS_ACTIVE"] = active
    args["FORMS_MAPS"] = conf.jinja("/conf/forms.maps", args)
    args["FORMS_REDIRECT"] = "$forms_redirect"
    if not args["FORMS_ACTIVE"]:
        fallback(args)
        args["FORMS_HTTP_FALLBACK"] = args["FORMS_FALLBACK"]
        return
    args["FORMS_TARGET"] = "forms-http" if os.getenv("FORMS_HTTP_HOST") == "forms-http" else "127.0.0.1"
    args["FORMS_LOCATION"] = conf.jinja("/conf/forms.location", args)


def render_nginx(args, destination):
    configure(args)
    template = "/conf/nginx.conf"
    overrides = glob.glob("/overrides/*.conf")
    directory = os.path.dirname(destination)
    if args["FORMS_LOCATION"] and overrides:
        mount = args["FORMS_MOUNT"].lower()
        for path, kind in override_locations(overrides, directory):
            if path is None:
                logging.warning("Cannot establish that an existing nginx location is disjoint "
                                "from the Forms mount; leaving it unregistered")
                unregister(args)
                break
            path = path.lower()
            if kind == "exact":
                conflict = path == mount or path.startswith(mount + "/")
            else:
                conflict = mount.startswith(path) or path.startswith(mount + "/")
            if conflict:
                logging.warning("Existing nginx location overlaps the Forms mount; leaving it unregistered")
                unregister(args)
                break
    if args["FORMS_LOCATION"] and overrides:
        # nginx expands operator includes itself, including nested includes.
        # Only drop the Forms mount if the same config works without it.
        with tempfile.NamedTemporaryFile(dir=directory) as candidate:
            conf.jinja(template, args, candidate.name)
            command = ["nginx", "-t", "-q", "-c", candidate.name]
            if subprocess.run(command, capture_output=True).returncode:
                baseline = args.copy()
                unregister(baseline)
                conf.jinja(template, baseline, candidate.name)
                if subprocess.run(command, capture_output=True).returncode == 0:
                    logging.warning("Forms mount conflicts with the existing nginx configuration; leaving it unregistered")
                    args = baseline
    conf.jinja(template, args, destination)
