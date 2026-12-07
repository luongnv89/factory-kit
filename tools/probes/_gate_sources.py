"""Source loading shared by the gate probes — adapter_precondition,
harness_admission and release_gate read their declared sources under one
contract, implemented once here."""

import hashlib
import json
from pathlib import Path


def _sha12(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
    except OSError:
        return None


def load_sources(sources, root, paths):
    """Read every source declared in ``sources`` once (``paths``
    overrides a declared path by name; ``root`` is the repository
    root paths are displayed relative to). Returns ``{name: {...}}``
    where ``status`` is ``ok`` | ``missing`` | ``unreadable`` |
    ``parse-error`` | ``wrong-kind`` — a non-ok status never crashes
    the audit."""
    out = {}
    for name, spec in sources.items():
        path = Path(paths.get(name, spec["path"]))
        try:
            display = str(path.resolve().relative_to(root))
        except ValueError:
            display = str(path)
        entry = {"path": display, "sha256": _sha12(path),
                 "status": "ok", "role": spec["role"]}
        if not path.exists():
            entry["status"] = "missing"
            out[name] = entry
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            entry["status"] = "unreadable"
            out[name] = entry
            continue
        if spec["fmt"] == "md":
            entry["text"] = text
        else:
            try:
                entry["json"] = json.loads(text)
            except ValueError:
                entry["status"] = "parse-error"
                out[name] = entry
                continue
            kinds = spec.get("kinds")
            ident = entry["json"].get("kind") or entry["json"].get("schema")
            if kinds and ident not in kinds:
                entry["status"] = "wrong-kind"
                entry["kind"] = ident
            else:
                entry["kind"] = ident
                entry["verdict"] = entry["json"].get("verdict")
        out[name] = entry
    return out


def _ok(src, name):
    return src.get(name, {}).get("status") == "ok"


def _text(src, name):
    return src.get(name, {}).get("text")


def _json(src, name):
    return src.get(name, {}).get("json")


def _src_status(src, names):
    """Disclose which of a gate's sources were actually consulted."""
    return {n: src.get(n, {}).get("status", "missing") for n in names}
