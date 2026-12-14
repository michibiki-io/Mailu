.. _mailbox-forwarding:

Mailbox identity for external automatic forwarding
==================================================

Set ``FORWARD_AS_MAILBOX=true`` in the Mailu instance environment when your
SMTP relay requires the From header and envelope sender of a forwarded
message to match an approved sender. The default is ``false``. Mailu accepts
``true`` and ``yes`` to enable the mode, and ``false`` and ``no`` to disable it,
regardless of case. Approve the canonical address of each forwarding mailbox
with your relay.

Use the matching Admin and Postfix images from the fork release. Upgrade
both components before enabling the mode. Both use the same Mailu instance
secret to authenticate queue routes.

Set ``RELAYHOST`` and the relay's usual SMTP authentication and TLS settings.
Mailu queues rewritten messages for the existing Postfix delivery routes.
Administrator transport overrides, including configured Relay domains,
still take precedence over the default relay. Without ``RELAYHOST``, Mailu
defers rewritten external forwarding branches. Disabling the mode restores
standard forwarding for new arrivals and allows previously queued branches
to finish.

For a rollback to an older Postfix image, disable the mode first. Check the
Postfix queue with ``postqueue -p`` and wait until no recipient at
``mailbox-forward.mailu.invalid`` remains before replacing the Postfix image.
Follow the same disable and drain sequence before rotating the shared
instance secret.

When overriding ``smtpd_recipient_restrictions``, keep the internal route
address check ``check_recipient_access pcre:/etc/postfix/mailbox_forward_access.cf``.
Postfix can include the internal route address in a delivery report if
processing fails before reinjection. The address contains the selected
recipients in a signed base32 record.

Mailu continues to use each mailbox's existing forwarding settings and
retains an unchanged local copy when the mailbox is configured to keep one.
Each external copy uses the canonical mailbox address in both SMTP MAIL FROM
and From, even when an inbound alias received the message. Its SMTP RCPT TO
and To contain the corresponding forwarding destination. Mailu preserves the
subject and MIME body, including HTML, attachments, and inline images. It
replaces the outer addressing and removes old authentication headers and
signatures before processing the new message through the mail filter.
When two mailboxes forward the same arrival to a shared destination, each
mailbox sends its own copy under its own address.

Reply uses the original message's valid Reply-To, or its valid From if there
is no usable Reply-To. When both are unusable, Mailu omits Reply-To. A reply
from Gmail is sent from the Gmail account to the original reply address.

The mode applies only to external automatic forwarding configured on a
mailbox. Normal submission, sender aliases, local recipients, direct
external aliases, and user-defined Sieve redirects keep their existing
behavior. When the mode suppresses external forwarding for a delivery
notification with an empty SMTP MAIL FROM or a message detected as returning
to the same forwarding mailbox, Mailu keeps one local copy of that arrival.
The delivery notification retains its empty SMTP MAIL FROM.
