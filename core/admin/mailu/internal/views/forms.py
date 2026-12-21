"""Read-only checks for the private Forms submission path."""

import os

from flask import abort, current_app, jsonify, request
import idna

from mailu import models
from mailu.internal import internal


def require_forms():
    if os.environ.get("FORMS_ENABLED", "").lower() != "true":
        abort(404)


@internal.get("/workload-submission/domains")
def submission_domains():
    if all(os.environ.get(flag, "").lower() != "true"
           for flag in ("FORMS_ENABLED", "WORKLOAD_SUBMISSION_ENABLED")):
        abort(404)
    return jsonify([domain.name for domain in models.Domain.query.all()])


@internal.get("/forms/mailbox")
def forms_mailbox():
    require_forms()
    address = request.args.get("address", "")
    local, _, domain = address.partition("@")
    delimiters = current_app.config.get("RECIPIENT_DELIMITER") or ""
    if not local or not domain or any(char in local for char in delimiters):
        return jsonify(False)
    try:
        canonical_domain = idna.encode(domain.lower()).decode("ascii")
    except idna.IDNAError:
        return jsonify(False)
    user = models.User.query.get(f"{local}@{canonical_domain}")
    if not user or not user.enabled or user.localpart != local:
        return jsonify(False)
    return jsonify(models.Domain.query.get(canonical_domain) is not None)
