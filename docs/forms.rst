Static site inquiries
=====================

Mailu Forms accepts a JSON inquiry and delivers it to configured recipients.
It is off by default. Use a matching fork release for front, Admin, Postfix,
webmail and Forms. The first four-image release at 2024.06.80-r1 does not
contain Forms. Examples in ``optional/forms/examples/`` use an illustrative
next tag. Substitute the published release and its upstream patch.

Start with ``forms.yaml``. Create a real, enabled primary mailbox for bounces.
Configured recipients can be local mailboxes, aliases or external addresses.
The display address defaults to ``forms@<DOMAIN>`` and
does not need an account. Set ``mail.from`` to override it. Both sender
domains must be managed Domains. The optional display name and fixed subject
allow Japanese. A configured ``reply_to_field`` supplies one validated address.
A field called ``subject`` only changes the body.

Public interface
----------------

Set ``FORMS_ENABLED=true`` on front, Admin and Forms. Enable the shared SMTP
listener separately on Admin and Postfix as described below. Share
``WEB_BASE_PATH`` across Mailu web components and Forms, and ``WEB_FORMS``
(default ``/forms``) across front and Forms. With an empty base and context
``/contact``, GET ``https://mail.example.com/forms/contact/api/v1/schema``.
With base ``/services/mail``, prepend that base once. Use slash-separated
nonempty ASCII alphanumeric, underscore or hyphen segments with a leading
slash and no trailing slash. Keep the mount clear of Mailu routes. Front
skips an invalid mount or one that overlaps a reserved Mailu route.
Front leaves the Forms mount unregistered when an existing nginx location
claims the same prefix, a parent prefix (including a custom catch-all
``location /``) or a path within the mount. This
also covers regular expressions whose mandatory path prefix overlaps
the mount. Front logs a warning and leaves Forms unregistered if a
custom location's path cannot be determined, as with an unanchored
regular expression, or if nginx rejects the
combined configuration. The other Mailu routes keep using the existing
configuration. Unclaimed Forms URLs return 404 even when Mailu has a
web root redirect. When front terminates TLS, the existing HTTP to
HTTPS redirect continues to apply to the unregistered mount.

Resolve the returned ``apiBasePath`` against the API origin. Append
``/validate`` or ``/sendmail`` and POST an application/json object of strings.
An authorized send always validates, even without a preceding validate.
Only schema GET permits a missing Origin. Allow the site's exact origin
(scheme, host, effective port). OPTIONS must request the route's method
and only Authorization, Content-Type and Idempotency-Key. After origin
approval Forms echoes it, varies on Origin and exposes Retry-After.

Use direct HTTPS with front's usual certificate and ports 80 and 443.
For external TLS termination use the Mailu reverse proxy configuration
(e.g. TLS_FLAVOR=mail), set REAL_IP_FROM to the proxy addresses only and
REAL_IP_HEADER=X-Real-IP. A terminating nginx can use this location on
both listeners, outside any server-level redirect::

    location ^~ /forms/ {
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_next_upstream off;
        proxy_pass http://front:80;
    }

Cover the exact mount too and adjust both paths for the base. Preserve
the prefix and request headers. Disable redirect, retries and ForwardAuth
for Forms at every hop. Public HTTP gets 403. Connection failure before a
response gets 503. These front errors omit CORS headers, so browser code
may see a network failure. Only front should reach Forms HTTP.

Use separate issuer clients, IDs, secret files and audiences for every
operation on every form. The issuer must serve HTTPS RFC 7662 POST with
client_secret_basic and accept a form-encoded token. For active tokens
return boolean active, exactly the expected aud (string or singleton
array) and boolean single_use (false for validation, true for submission).
Expiration is checked if supplied. No scope is needed. The issuer must
check audience before consumption and atomically consume a valid submission
token before responding. Test simultaneous uses and wrong-client requests
with your staging issuer. Never give Forms the Admin API token.

Serve ``optional/forms/dev/`` separately on a trusted HTTPS development
origin. Enter a schema URL and paste tokens issued to the test site. Use a
fresh submission token for every click, including corrections and result
lookups. The client retains a random key for unchanged input until New
inquiry. Avoid reloading the page during lookup. A production client
should retain the key for the whole attempt and avoid automatic retries.

Field order, labels, defaults, options, rules, codes and messages are
public. Use a named validator tag such as ``jp_phone``, ``oneof=a b`` or
``max=4000``, or a Go regular expression in ``pattern`` instead of tag.
Use string values even for number controls. Set ``mail.template_path`` to the
path of a trusted Pongo2 template mounted inside the Forms container. Omit
the setting to use the embedded HTML. The template receives
ordered ``fields`` (Name, Label, Value), individual field values,
``contact_name``, ``homepage_url``, ``submitted_at``, ``mail_locale``,
``mail_title`` and ``submitted_at_label``. Keep autoescaping on and use
submitted values in text nodes. Time uses an IANA location and Go layout.

Set ``mail.locale`` to ``ja`` or ``en`` (the default) for each form.
``mail.translations`` can override the subject, display name, contact name
and field labels for each language. Key ``field_labels`` by the same field
names used in the schema. Entries omitted from the selected translation
use the base mail settings and field labels. The embedded template
translates the heading and timestamp label. Submitted text and public
schema labels retain their original language, and locale is resolved from
operator configuration when Forms starts.

Delivery and recovery
---------------------

A dedicated persistent Redis with AOF, synchronous fsync and no eviction
holds the rolling windows and key results. Restrict access to Forms.
Keep all replicas on the same store. Defaults are 65,536 body bytes,
60 attempts and 20 previous authorization or validation errors per rolling
minute per form, operation and IPv4 address or IPv6 /64. Process slots
are independent (16 validate and 4 sendmail). These limits return 429
before introspection. Hourly limits count recipients, default 20 per form
and 100 globally. Their 429 follows token consumption. Respect Retry-After.
An attempted SMTP transaction always spends its quota.

Send one optional Idempotency-Key of 1 to 200 visible ASCII characters
without spaces. The default retention is 600 seconds from reservation and
must exceed the 30-second processing deadline. Use a fresh token with
the same key, form and input to check a result. Only 200 means accepted
by the queue. A recorded success replays across replicas and restarts.
409 means different content, processing or uncertain delivery. Render
failure (500), exhausted quota or definitive SMTP rejection (503) release
the key. A lost final reply or recording failure returns 503 and can
leave delivery uncertain. Avoid creating another key to bypass a conflict.
There is no duplicate protection after expiry, state loss or key omission.

400 includes field errors where available. Display messages as plain text.
401 requires a valid token, 403 indicates origin or permission failure,
413 requires a smaller request and 415 requires JSON. Inspect X-Request-ID
and structured status logs. Run ``/forms health`` and ``/forms metrics``
inside the container. These use a private Unix socket. Configuration
errors yield 503 throughout the active mount. Redis or issuer outages
affect POSTs. Admin checks managed domains and the exact enabled bounce
mailbox at startup. Temporary failures retry every five seconds. Until
confirmed only the affected sendmail is unavailable. Definitive results
are cached. Restart Forms after domain or bounce mailbox changes.

Internal workload submission
----------------------------

Postfix port 10028 is an opt-in private SMTP submission endpoint shared by
Forms and other workloads. Set ``WORKLOAD_SUBMISSION_ENABLED=true`` on Admin
and Postfix independently of ``FORMS_ENABLED``. Clients must use STARTTLS and
verify the server name and CA. This listener offers no SMTP AUTH, XCLIENT
or XFORWARD.

The envelope sender and the single visible From address must each use an
exact domain managed by Mailu. The local part can be chosen by the workload.
An unavailable Admin domain lookup causes a temporary SMTP failure.
Messages pass through Rspamd and normal Postfix delivery. Recipients can
be internal or external, and normal aliases and forwarding apply. Forms
uses only the recipients in its configuration.

The default ``mtls`` mode works in Compose and Kubernetes. It requires a
client certificate issued by the CA assigned to workload submission.
Kubernetes can alternatively use ``cilium`` mode, where a Cilium policy limits
access to explicitly named namespace and ServiceAccount pairs. Clients in
that mode still validate the server certificate.

Deployment
----------

Issue a server certificate with a DNS SAN of ``smtp`` for Compose or
``workload-smtp`` for Kubernetes. For mutual TLS, also issue a client
certificate with clientAuth usage. For Forms, use PEM certificate files containing only
certificate blocks and a key file containing one matching unencrypted
private key block. Start PEM markers at the beginning of their lines.
Keep the CA signing keys offline. Create two directories outside the
repository.

* ``server/`` holds server.pem, server.key and client-ca.pem for Postfix.
* ``client/`` holds smtp-ca (server CA), forms-cert, forms-key, validate
  and sendmail (issuer secrets), and store containing
  ``redis://forms-store:6379/0`` for the isolated examples.
  Ensure UID 65532 can read the mounted client files. Restrict host access.

For Compose place forms.yaml and the example rspamd-logging.inc beside
the two directories. Export FORMS_DIR with that absolute directory and
FORK_TAG with the selected release. Set DOMAIN and WEB_BASE_PATH in the
Mailu environment file and pass it to Compose with ``--env-file``. Compose
uses one interpolated WEB_BASE_PATH for all four services. Shell variables
take precedence over the file. If the base instance runs Webmail, append
``-f optional/forms/examples/compose-webmail.yaml`` after the Forms overlay
and before the subcommand in both commands below.
Check that the example subnet is
unused and the Mailu network is named default in Compose. Keep one Forms
instance. Only front and Forms join forms_http. The fixed front address
leaves the Forms IP free during late startup. No port is published::

    docker compose --env-file mailu.env -f docker-compose.yml -f optional/forms/examples/compose.yaml config
    docker compose --env-file mailu.env -f docker-compose.yml -f optional/forms/examples/compose.yaml up -d

For official chart 2.8.0 use release name mailu and the actual Pod CIDR for
subnet. Adapt the Admin service name and selectors if the release name
changes. Set the Forms sidecar's DOMAIN to the instance domain and edit the
shared WEB_BASE_PATH value under front.extraEnvVars. The YAML anchor in the
example applies that value to front, Forms, Admin and enabled Webmail.
Merge existing extraEnvVars and volumes explicitly since Helm replaces
lists. With the intended namespace and context selected::

    kubectl create configmap forms-config --from-file="$FORMS_DIR/forms.yaml"
    kubectl create secret generic forms-client --from-file="$FORMS_DIR/client"
    kubectl create secret generic forms-server --from-file="$FORMS_DIR/server"
    kubectl create configmap forms-rspamd-logging --from-file=logging.inc=optional/forms/examples/rspamd-logging.inc
    kubectl apply -f optional/forms/examples/resources.yaml
    helm upgrade --install mailu mailu/mailu --version 2.8.0 -f instance.yaml \
      -f optional/forms/examples/helm.yaml --set subnet="$POD_CIDR"

The overlay mounts client credentials only in the sidecar and server
credentials only in Postfix. The separate ClusterIP selects Postfix on
10028. The chart's Service is unchanged. Chart NetworkPolicies permit
same-release traffic and front egress. The Redis ingress policy selects
front. Use an enforcing CNI and allow DNS, issuer, Admin, Redis and SMTP
traffic under any additional policies. The Service alone does not restrict
sources. The sidecar binds loopback and has exec liveness only. Dependency
errors leave existing front readiness independent. A missing image, mount
failure, crash or Pod restart may remove the Pod from service. Recreate
workloads after changes. For rollback disable Forms first, allow in-flight
work to finish and retain Redis through the result lookup window.

For Cilium, apply ``optional/forms/examples/cilium-submission.yaml`` with
the release namespace, labels and allowed ServiceAccounts for your
installation. Keep the Cilium agent's default ``allowLocalhost=auto``
setting. The explicit deny on TCP 10028 includes node identities.
Assign the front Deployment its own
ServiceAccount using a GitOps patch or Helm post-renderer. Keep the allowed
namespace and ServiceAccount pairs in both the allow and deny rules.
The explicit denies are scoped to TCP 10028 and take precedence over the
chart's same-release rule. Before switching modes, verify that an allowed
Pod can connect and that unauthorized Pods, including Pods from the same
Mailu release, cannot reach the port via either the Service or the Postfix
Pod IP. Check both paths from the Postfix node as well, and verify existing
Mailu ports and probes. The example was exercised with Cilium 1.20.6.

Set ``WORKLOAD_SUBMISSION_MODE=cilium`` on Postfix and the Forms sidecar
only after the policy is enforced. Omit ``cert_file`` and
``key_file`` in forms.yaml and remove the client certificate, key and
client CA from the mounts. Keep the server certificate, key and the CA
used by clients to verify the server. The client uses its native SMTP
STARTTLS connection to ``workload-smtp:10028``.

Both deployment overlays apply a Rspamd logging override at warning level
without message-level details. This is shared by the installation's spam
scanner. Message scanning and spam actions continue to run. If the scanner
already has an override for logging.inc, merge the settings into that file.

Build and verification
----------------------

From the repository root run::

    docker buildx bake -f tests/build.hcl forms --set forms.platform=linux/amd64,linux/arm64
    python3 -m unittest discover tests/release
    bash tests/forms/unit.sh

See ``tests/forms/README.md`` for isolated deployment checks.
Validation, the template and browser code were adapted from
michibiki-io/mx-api-go at 2f92c5a58a1048aec2bba012e4c4e7a8e41197ca.
The MIT notice is in ``optional/forms/LICENSE.mx-api-go``.
