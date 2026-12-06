#!/usr/bin/env python3
"""Secret-reference resolution for the publication credential (#144).

The manifest names the factory's publication token by an approved
secret-storage reference (``publication.token``, CFG08), never by
value. This module turns that reference into the token at call time,
inside the broker's process only, and fails closed: a reference it
cannot resolve raises :class:`SecretUnavailable`, and the caller never
falls back to an ambient credential.

Only ``env:<NAME>`` resolves today. The other approved schemes
(``hermes-secrets``, ``bw``, ``op``, ``vault``) validate in the
manifest but raise here until a reader for each ships. Error messages
name the reference, never a value.
"""

from __future__ import annotations

import os

from factory_kit.config.schema import SECRET_REF_SCHEMES

__all__ = ["SecretUnavailable", "env_ref_name", "resolve_secret_ref"]


class SecretUnavailable(Exception):
    """A secret reference that cannot be resolved to a usable value."""


def env_ref_name(ref):
    """The variable name of an ``env:<NAME>`` reference, else ``None``."""
    if not isinstance(ref, str):
        return None
    scheme, _, name = ref.partition(":")
    return name if scheme == "env" and name else None


def resolve_secret_ref(ref, environ=None) -> str:
    """The secret ``ref`` names, read from ``environ`` (default
    ``os.environ``) for an ``env:`` reference. Raises
    :class:`SecretUnavailable` for anything else: not a reference, an
    unapproved or unsupported scheme, an unset or empty value."""
    if not isinstance(ref, str) or ":" not in ref:
        raise SecretUnavailable("not a secret reference")
    scheme = ref.partition(":")[0]
    if scheme not in SECRET_REF_SCHEMES:
        raise SecretUnavailable(f"{scheme!r} is not an approved secret "
                                "scheme")
    name = env_ref_name(ref)
    if name is None:
        raise SecretUnavailable(f"{ref}: the {scheme} scheme cannot be "
                                "resolved yet — use an env: reference")
    value = (os.environ if environ is None else environ).get(name)
    if value is None:
        raise SecretUnavailable(f"{ref}: not set")
    value = value.strip()
    if not value:
        raise SecretUnavailable(f"{ref}: empty")
    return value
