"""Seed an isolated instance for the SMTP relay regression."""

import os

from mailu import create_app, models
from socrate import system
from socrate.mailbox_forward import KEY_NAME


system.set_env(["SECRET", KEY_NAME], cleanup_pids=False)
app = create_app()
with app.app_context():
    models.db.create_all()
    mail = models.Domain(name="mail.example")
    rows = [
        mail,
        models.Alternative(name="alternate.example", domain=mail),
        models.User(
            domain=mail, localpart="keep", password="fixture-only",
            forward_enabled=True, forward_keep=True,
            forward_destination=["answer@outside.example", "local@alternate.example", "temp@outside.example"],
        ),
        models.User(
            domain=mail, localpart="drop", password="fixture-only",
            forward_enabled=True, forward_keep=False,
            forward_destination=["answer@outside.example", "second@outside.example"],
        ),
        models.User(
            domain=mail, localpart="failure", password="fixture-only",
            forward_enabled=True, forward_keep=False,
            forward_destination=["permanent@outside.example"],
        ),
        models.User(
            domain=mail, localpart="self", password="fixture-only",
            forward_enabled=True, forward_keep=False,
            forward_destination=["answer@outside.example", "Self@Alternate.Example"],
        ),
        models.User(domain=mail, localpart="local", password="fixture-only"),
        models.User(domain=mail, localpart="submission", password="fixture-only"),
        models.Alias(domain=mail, localpart="submission-alias", destination=["submission@mail.example"]),
        models.Alias(domain=mail, localpart="alias", destination=["keep@mail.example"]),
        models.Alias(domain=mail, localpart="direct", destination=["legacy@outside.example"]),
        models.Alias(domain=mail, localpart="from", destination=["local@mail.example"]),
        models.Relay(name="routed.example", smtp="[relay]:2526"),
        models.User(
            domain=mail, localpart="routed", password="fixture-only",
            forward_enabled=True, forward_keep=False,
            forward_destination=["relay-test@routed.example"],
        ),
    ]
    models.db.session.add_all(rows)
    models.db.session.commit()
    mail.dkim_key = models.dkim.gen_key()
    mail.save_dkim_key()

os.execvp("gunicorn", ["gunicorn", "-b", "0.0.0.0:8080", "mailu:create_app()"])
