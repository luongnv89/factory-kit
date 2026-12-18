"""factory_kit.notifications — durable notification outbox (§7.1, §7.3)
and the live Telegram leg (#86).

PRD §7.1 ``notification_delivered``/``notification_failed``, §7.3
"Telegram delivery failure — 3 bounded retries over at least 60
seconds" (issue #18 / Task 3.4, F07 A1/A6).

The operator channel is a best-effort transport over a *durable* outbox:
every signal first commits a pending ``notification_outbox`` row, then
the transport is attempted. A crash between commit and send — or a
Telegram outage mid-flight — loses nothing: the pending row survives,
the injected clock schedules bounded retries, and the terminal
``failed`` outcome stays locally visible (alert + event) while the
committed task/control state it reported is never rolled back.

- :mod:`factory_kit.notifications.outbox` — :class:`NotificationService`
  plus the retry-window constants, the destination-reference rule and
  the body sanitizer (:func:`sanitize_body`).
- :mod:`factory_kit.notifications.telegram` —
  :class:`HermesTelegramTransport`, the live send through
  ``hermes send`` (credentials stay in Hermes; the CLI stays the
  approval channel).
- :mod:`factory_kit.notifications.telegram_bot` — the opt-in,
  standalone direct Bot API long-polling adapter (#224).
- :mod:`factory_kit.notifications.format` — the ready-to-approve and
  park messages and the per-chat fan-out over the allowlist.
"""

from .format import (
    allowlisted_destinations,
    already_sent,
    approval_message,
    fan_out,
    next_action_for,
    park_message,
    push_park,
)
from .outbox import (
    DESTINATION_REF_RE,
    MAX_MESSAGE_CHARS,
    MAX_RETRIES,
    MIN_RETRY_WINDOW_S,
    RETRY_SPACING_S,
    NotificationService,
    sanitize_body,
)
from .telegram import HermesTelegramTransport, telegram_transport_for

__all__ = [
    "DESTINATION_REF_RE",
    "MAX_MESSAGE_CHARS",
    "MAX_RETRIES",
    "MIN_RETRY_WINDOW_S",
    "RETRY_SPACING_S",
    "HermesTelegramTransport",
    "NotificationService",
    "allowlisted_destinations",
    "already_sent",
    "approval_message",
    "fan_out",
    "next_action_for",
    "park_message",
    "push_park",
    "sanitize_body",
    "telegram_transport_for",
]
