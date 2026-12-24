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
A send always validates, including when the client skips validate.
Only schema GET permits a missing Origin. Allow the site's exact origin
(scheme, host, effective port). OPTIONS must request the route's method
and only Content-Type and Idempotency-Key. After origin
approval Forms echoes it, varies on Origin and exposes Retry-After.

For public deployment, route the Forms mount and all paths beneath it
through a gateway. Keep front's HTTP and HTTPS listeners on a private
network or use a firewall to allow web traffic to front only from the
gateway. An overlapping nginx location on front disables the Forms mount.
Apply IP-based limits and abuse controls at the gateway. For forms that
require authentication, use gateway authentication such as ForwardAuth.
CORS controls browser cross-origin access. Requests admitted to a public
form can spend its delivery quota.

When a gateway requires cross-origin browsers to send credential headers or
cookies, handle the preflight and all browser-facing CORS headers at the
gateway, including on error responses. Forms applies its configured Origin
policy to forwarded requests and serves preflight for the two headers above.
The Forms response does not enable credentialed CORS.

Use HTTPS on the public gateway. To use HTTPS between the gateway and
front, use front's usual certificate. If Mailu uses HTTP-01 to obtain its
certificate, forward ``/.well-known/acme-challenge/`` to front separately
on public port 80 as described in :doc:`web-subpath`.
For TLS termination at the gateway, use the Mailu reverse proxy
configuration (e.g. TLS_FLAVOR=mail). Set REAL_IP_FROM to the proxy addresses
only and REAL_IP_HEADER=X-Real-IP. A terminating nginx can use this location on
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
the prefix and request headers. Disable HTTP redirects and upstream POST
retries for Forms at each hop. Front returns 403 for public plain HTTP.
Front returns 503 on a connection failure before a response. These front
errors omit CORS headers, so browser code may see a network failure.
Only front should reach Forms HTTP.

Serve ``optional/forms/dev/`` separately on a trusted HTTPS development
origin with access to the Forms routes. Enter the schema URL. The client
retains a random key for unchanged input until New inquiry. Avoid reloading
the page during a result lookup. A production client should retain the key
for the whole attempt.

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
Keep all replicas on the same store. The default request body limit is
65,536 bytes. Process slots are independent (16 validate and 4 sendmail).
Hourly limits count recipients, default 20 per form and 100 globally.
Concurrency and hourly limits return 429. Respect Retry-After.
An attempted SMTP transaction always spends its quota.

Send one optional Idempotency-Key of 1 to 200 visible ASCII characters
without spaces. The default retention is 600 seconds from reservation and
must exceed the 30-second processing deadline. Use the same key, form
and input to check a result. A 200 response confirms queue acceptance.
A recorded success replays across replicas and restarts.
409 means different content, processing or uncertain delivery. Render
failure (500), exhausted quota or definitive SMTP rejection (503) release
the key. A lost final reply or recording failure returns 503 and can
leave delivery uncertain. Avoid creating another key to bypass a conflict.
There is no duplicate protection after expiry, state loss or key omission.

400 includes field errors where available. Display messages as plain text.
403 from Forms indicates an origin or preflight rejection,
413 requires a smaller request and 415 requires JSON. Inspect X-Request-ID
and structured status logs. Run ``/forms health`` and ``/forms metrics``
inside the container. These use a private Unix socket. Configuration
errors yield 503 throughout the active mount. When Redis is unavailable,
validate continues to validate input and sendmail returns 503 without
starting a new delivery. Admin checks managed domains and the exact enabled
bounce mailbox at startup. Temporary failures retry every five seconds. Until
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

Both Forms and Submission are disabled by default. Enable the Submission
flag on Admin and Postfix and pass the same value to Forms. With Forms
enabled and Submission disabled, sendmail returns 503. The Forms SMTP target
defaults to ``workload-smtp``. Set
``FORMS_SMTP_HOST`` to that name or the direct Service FQDN. The port stays
10028. An invalid name disables sendmail while schema and validate remain
available.

Postfix defaults to ``WORKLOAD_SUBMISSION_MODE=tunnel`` when enabled.
The sending tunnel uses Ghostunnel and the receiver uses stunnel. Postfix
and the sending tunnel listen on IPv4 loopback. The tunnels use mutual TLS
and pass SMTP replies through without queueing messages. The inner SMTP
session still negotiates mandatory STARTTLS with Postfix.
Use ``direct`` only in Kubernetes with verified external workload admission.
Postfix checks the read-only allow-direct file and serves neither mode with
invalid server credentials. In that case look for
``WORKLOAD_SUBMISSION_CONFIG_ERROR`` in Postfix's startup logs.

Certificates
------------

Issue a dedicated Postfix server certificate for ``workload-smtp`` in tunnel
mode, or for the direct Service FQDN in direct mode. Use a matching private
key. Supply only the CA bundle to SMTP clients. Remove any
``cert_file`` and ``key_file`` entries from Forms' smtp_tls settings.

For tunnel mode issue a separate receiver certificate for
``workload-smtp-tunnel`` in Compose, or the receiver Service FQDN on
Kubernetes. Issue a clientAuth certificate to each allowed sender through a
dedicated client CA. The receiver trusts that CA. On each new connection
the sender resolves the receiver and verifies its certificate chain and
validity. Ghostunnel's ``--verify-dns`` requires the receiver certificate to
contain the configured DNS SAN. A matching Common Name alone is rejected.

Keep keys in the process-specific Secret/file mounts. The example tunnel
images run as UID 65532. When using Compose bind-backed secrets, keep the
containing directory restricted and ensure the mounted files are readable by
their container users. After renewal, reload Postfix and recreate the tunnel
containers with their owning Pods or Compose services before expiry. Confirm
that new connections use the updated certificate.

Compose
-------

The Compose examples use the default Mailu network and a dedicated
``forms_http`` subnet. Set ``FORMS_DIR`` to an absolute configuration
directory and set ``FORK_TAG``, ``DOMAIN`` and any web subpath in the Mailu
environment file. Place forms.yaml, rspamd-logging.inc and
stunnel-receiver.conf from the examples in that directory.

* ``client/`` contains smtp-ca and store. Use
  ``redis://forms-store:6379/0`` for the example Redis.
* ``server/`` contains server.pem and server.key for Postfix.
* ``tunnel/`` contains receiver.pem, receiver.key, workload-ca.pem, forms.pem,
  forms.key and receiver-ca.pem for the two tunnels.

Use the base overlay alone for Forms without Submission. For both features,
set ``FORMS_ENABLED=true``, select the ``forms`` profile, and include the
tunnel overlay. If the base instance runs Webmail, also include
``compose-webmail.yaml``. Use identical options for render and startup::

    examples=optional/forms/examples
    docker compose --env-file mailu.env --profile forms -f docker-compose.yml \
      -f "$examples/compose.yaml" -f "$examples/compose.tunnel.yaml" config > compose-rendered.yaml
    python3 tests/forms/render.py --compose compose-rendered.yaml
    docker compose --env-file mailu.env --profile forms -f docker-compose.yml \
      -f "$examples/compose.yaml" -f "$examples/compose.tunnel.yaml" up -d

With Forms disabled keep ``FORMS_ENABLED=false`` and omit the profile. The
receiver can continue serving other authorized workloads. Give each workload
its own client certificate and sender tunnel sharing that workload's
namespace. Avoid host networking. Attach the SMTP name ``workload-smtp`` to
127.0.0.1 in each sender workload. The example attaches the receiver name as
an alias of the Postfix container. When recreating a namespace owner,
recreate its corresponding tunnel container in the same operation. To
disable Submission or correct a mistaken mode, use the previous enabled
configuration to stop any existing tunnels explicitly before leaving the
overlay out. When disabling Forms alone also stop its existing containers.

Kubernetes
----------

Use official chart 2.8.0, with release name and namespace ``mailu`` in the
examples. Adapt namespace, Service selectors, Pod CIDR and DNS SANs for
other deployments. Apply ``resources.yaml`` for the Forms store and create the
Forms configuration and client Secrets as shown by the Compose file layout.
Mount ``submission-server`` with keys server.pem and server.key. Use the base
``helm.yaml`` for Forms without Submission.

Select either ``values-tunnel.yaml`` and ``tunnel.yaml`` or
``values-direct.yaml`` and ``direct.yaml`` in addition to the base. Keep every
existing entry when merging Helm list values, including the Forms sidecar,
mounts and container environment. Set the same WEB_BASE_PATH in the front,
Forms, Admin and Webmail. The overlays copy lists, so update the copied
paths and Forms DOMAIN for your deployment. For shared Submission without
Forms, disable Forms in front and Admin and remove the Forms container
and Forms sender from the final front list. Postfix, Forms and all tunnel
namespace owners require private Pod networks.

In tunnel mode mount Secrets ``postfix-tunnel`` (receiver-cert, receiver-key,
workload-ca) and ``forms-tunnel`` (sender-cert, sender-key, receiver-ca).
The receiver loads its stunnel configuration from the ``tunnel.yaml``
ConfigMap. The sender uses the Ghostunnel arguments in
``values-tunnel.yaml``. When the namespace or cluster DNS suffix differs,
set both ``--target`` and ``--verify-dns`` to use the receiver Service FQDN.
Give other authorized workloads their own sender containers and Secrets.
When chart NetworkPolicy is enabled, allow selected cross-namespace
senders to the receiver on TCP 10465. No Service exposes TCP 10028 in this mode::

    helm template mailu "$CHART" -n mailu -f instance.yaml -f "$examples/helm.yaml" \
      -f "$examples/values-tunnel.yaml" > rendered.yaml
    python3 tests/forms/render.py --kubernetes rendered.yaml "$examples/tunnel.yaml"

For Cilium direct, assign the front Deployment the dedicated
``mailu-front`` ServiceAccount through your Helm post-renderer or GitOps
patch. The supplied Cilium policy allows explicitly listed namespace and
ServiceAccount pairs including those outside the release. Its denies take
precedence over the chart's broad allow-internal on 10028 only. Preserve
the cluster-wide Cilium settings. Apply the policy and the direct Service
before the permit and validate the rendered closed stage::

    python3 tests/forms/render.py --admission cilium --direct-closed --kubernetes direct-rendered.yaml \
      "$examples/direct.yaml" "$examples/cilium-submission.yaml"

From an allowed Pod, the closed listener must return connection refused
through the Service and Pod IP. Unauthorized clients must time out or
produce a policy drop. Confirm TCP 25 still works for existing clients.
Verify node and hostNetwork sources as well. Validate the opening stage,
apply the separate permit, recreate Postfix and repeat the checks::

    python3 tests/forms/render.py --admission cilium --kubernetes direct-rendered.yaml \
      "$examples/direct.yaml" "$examples/cilium-submission.yaml" "$examples/direct-permit.yaml"

Other admission providers require the same observed isolation and can use
``--admission external`` for the render checks. On removal delete the permit,
recreate Postfix and confirm the old listener is gone on every Pod before
removing the policy. Removing only the permission file does not affect a
running listener. The normal Postfix Service keeps its existing ports.

Runtime connection failures affect only Submission. A failed sidecar
startup, Pod restart or missing required volume can make a front or
Postfix Pod unavailable. For rollback stop new Forms submissions first
and retain Redis through the result lookup window.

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
