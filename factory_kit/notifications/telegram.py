#!/usr/bin/env python3
"""Live Telegram transport for the notification outbox (issue #86).

:class:`HermesTelegramTransport` is the callable the outbox's injected
transport seam expects: ``(destination_ref, text) -> bool``. It shells
out to ``hermes send``, which reuses the Telegram credentials Hermes
already holds — factory-kit never reads, stores or passes a bot token.

Boundaries:

- **The CLI stays the approval channel.** Messages are one-way
  notices; chat replies are never read, and approving or rejecting is
  only ever done with ``python3 -m factory_kit.run approve|reject``.
- **Credentials stay in Hermes.** The argv names only the restricted
  destination reference; the body rides stdin, never argv, so it cannot
  show up in a process listing or be read as an option.
- **Restricted destinations only.** A reference that is not the
  numeric ``telegram:<id>`` form is refused before any process starts.
- **Honest outcome.** Exit 0 is the only success; anything else is a
  failed send the outbox retries. ``OSError``/``TimeoutExpired``
  propagate to the outbox boundary, which records the exception name.
"""

from __future__ import annotations

import subprocess

from .outbox import DESTINATION_REF_RE

__all__ = ["HermesTelegramTransport", "telegram_transport_for"]


class HermesTelegramTransport:
    """Send one message through ``hermes send``.

    - ``hermes_bin`` — the Hermes executable.
    - ``runner`` — injectable ``subprocess.run`` (tests pass a fake).
    - ``timeout_s`` — per-send ceiling.
    """

    def __init__(self, hermes_bin="hermes", *, runner=subprocess.run,
                 timeout_s=30.0):
        self.hermes_bin = hermes_bin
        self._runner = runner
        self.timeout_s = float(timeout_s)

    def send(self, destination_ref, text):
        """Deliver ``text`` to ``destination_ref``; ``True`` only when
        Hermes exits 0."""
        destination_ref = str(destination_ref or "").strip()
        if not DESTINATION_REF_RE.match(destination_ref):
            return False
        if not isinstance(text, str) or not text.strip():
            # An empty stdin would leave hermes waiting or sending
            # nothing useful — never a send.
            return False
        proc = self._runner(
            [self.hermes_bin, "send", "--to", destination_ref,
             "--file", "-", "--quiet"],
            input=text, text=True, encoding="utf-8",
            capture_output=True, timeout=self.timeout_s)
        return proc.returncode == 0

    __call__ = send


def telegram_transport_for(effective, hermes_bin="hermes"):
    """The live transport when the manifest allowlists at least one
    Telegram chat (``authorization.telegram_chats``); ``None``
    otherwise, so the outbox keeps its no-op default."""
    chats = ((effective or {}).get("authorization") or {}).get(
        "telegram_chats") or []
    if not chats:
        return None
    return HermesTelegramTransport(hermes_bin)
