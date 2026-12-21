"""The committed log: which fields of which event kind are free text, and the per-event
redaction that applies them (D-unify 6).

`LOG_TEXT_FIELDS` and `LOG_VERBATIM_FIELDS` are DERIVED from the event-kind declarations
(`core.eventkinds.EVENT_KINDS`): a kind's `text` and `lookup` rows. A new kind declares
them in its own `ddflow/templates/events/<owner>.toml` and edits nothing here.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from typing import TYPE_CHECKING

from ..eventkinds import (
    EVENT_KINDS as _KINDS,
)
from ..eventkinds import (
    text_fields as _text_fields,
)
from ..eventkinds import (
    verbatim_fields as _verbatim_fields,
)
from .engine import _Pass
from .pattern import _HOST, _IPV4, _IPV6, _is_private, _loop
from .private import strip_private

if TYPE_CHECKING:
    from .profiles import Redactor

#: Event kind -> the `data` fields that hold free text. `EventLog._write` runs these through
#: the `log` profile, so a secret, a LAN address, the machine's hostname or a home path in a
#: gate's output tail, a bug summary or a lesson is never committed (bug B5deba76d04).
#: A string field is redacted whole; a dict or list field is redacted leaf by leaf, whatever
#: its keys. These are the fields that are text even where their name is a known lookup name.
LOG_TEXT_FIELDS: Mapping[str, tuple[str, ...]] = _text_fields(_KINDS.values_list())

#: (kind, field) pairs that are compared or opened, though their name is not in
#: `LOG_VERBATIM_NAMES`, each with why (the kind's `lookup` rows).
LOG_VERBATIM_FIELDS: Mapping[tuple[str, str], str] = _verbatim_fields(_KINDS.values_list())

#: Field NAMES that are ids, digests, shas, paths or numbers something looks up by, in every
#: kind: written as given. The default is the other way round -- a field not listed here (or in
#: `LOG_VERBATIM_FIELDS`) is redacted, so a field the vocabulary does not know of (a `--note` on a
#: claim, a `--reason` on a link, a review's feedback) cannot be committed as typed.
LOG_VERBATIM_NAMES = frozenset(
    {
        "base", "branch", "digest", "duplicate_of", "extends", "fix_task", "fixes", "globs",
        "hash", "head", "id", "ids", "needs", "number", "parent", "path", "paths", "related",
        "resources", "sha", "subject", "supersedes", "tags", "tree", "url", "v", "worktree",
    }
)  # fmt: skip

#: Field names that are free text in every kind (the dedupe verdict quotes candidates).
LOG_TEXT_NAMES = frozenset({"dedupe"})

#: `(kind, field)` pairs that are compared byte-for-byte and are never a URL or a path, so
#: the network pass must skip them: a gated-command verb word is compared with the canonical
#: verb (`approvals.consume`), and one whose site ends in `.local` must not be rewritten into
#: `[REDACTED:host]` (bug B31f83a9d7b). Other verbatim fields that CAN carry a private host
#: (url, path, worktree, branch, tags, globs) keep the network pass (bug Ba2df74d558).
LOG_NO_NETWORK_FIELDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("ask.requested", "verb"),
        ("ask.consumed", "verb"),
    }
)


#: `(definition kind, field)` pairs whose text keeps its e-mail-shaped parts in the committed log:
#: the e-mail pass is skipped for them and for nothing else (secrets, paths, hosts and names are
#: still masked). Each carries WHY. The list is explicit on purpose: a later addition is a
#: reviewed change to this table and to tests/test_log_redaction_exempt_fields.py, never a
#: pattern. E-mail-shaped text in any other field or kind is masked as before.
LOG_EXEMPT_DEF_FIELDS: Mapping[tuple[str, str], str] = {
    ("constellation_member", "remote"): (
        "a git remote (user@host:path) is the address a member is restored from; the e-mail pass "
        "turned git@host into [REDACTED:email] and made the record unrestorable "
        "(B4588f50270, D-constellation-remote-redaction-2026-11-14); the kind refuses a remote "
        "with a credential or whitespace"
    ),
}


def redact_def_fields(def_kind: str, fields: Mapping[str, object], redactor: Redactor) -> dict:
    """The ``fields`` of a definition of ``def_kind`` redacted leaf by leaf, except that a field
    in `LOG_EXEMPT_DEF_FIELDS` keeps its e-mail-shaped text (and only that)."""
    out = {}
    for k, v in _clean_keys(list(fields.items())):
        keep = (def_kind, k) in LOG_EXEMPT_DEF_FIELDS
        out[k] = _map_leaves(
            v, lambda s, keep=keep: redactor.text(strip_private(s)[0], keep_email=keep).text
        )
    return out


def redact_network(text: str) -> str:
    """`text` with only its private addresses and private host names marked: the pass a
    lookup field gets, since an id or a sha has neither and a URL or path may (Ba2df74d558)."""
    p = _Pass(text)
    for pat, kind, ip_type in (
        (_IPV4, "ipv4", ipaddress.IPv4Address),
        (_IPV6, "ipv6", ipaddress.IPv6Address),
    ):
        # loopback is the default of a local endpoint: not a leak, and the repo guard allows it
        p.sub(pat, kind, keep=lambda m, t=ip_type: not _is_private(m.group(1), t) or _loop(m, t))
    p.sub(_HOST, "host")
    return p.text


def _clean_keys(items) -> list[tuple[object, object]]:
    """``(key, value)`` pairs with every `<private>` span stripped from a string key (bug
    Bcdac6b1513). A key that empties or collides with another keeps its value under a
    numbered key, so stripping loses nothing and no span survives. A key with no mark is
    returned as it came."""
    out: list[tuple[object, object]] = []
    taken = {k for k, _ in items if isinstance(k, str) and strip_private(k)[1] == 0}
    for k, v in items:
        name = k
        if isinstance(k, str) and (clean := strip_private(k))[1]:
            base, n = clean[0] or "private", 1
            name = base
            while name in taken:
                n += 1
                name = f"{base}#{n}"
            taken.add(name)
        out.append((name, v))
    return out


def _map_leaves(value: object, fn) -> object:
    """``value`` with ``fn`` applied to every string leaf, whatever its key; a `<private>`
    span in a mapping key is stripped too (`_clean_keys`)."""
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, Mapping):
        return {k: _map_leaves(v, fn) for k, v in _clean_keys(list(value.items()))}
    if isinstance(value, (list, tuple)):
        return [_map_leaves(v, fn) for v in value]
    return value


def network_leaves(value: object) -> object:
    """``value`` with `redact_network` applied to every string leaf."""
    return _map_leaves(value, redact_network)


def redact_leaves(value: object, redactor: Redactor) -> object:
    """``value`` with every string leaf redacted, whatever its key: the keys of a text field
    come from data (gate names, `def` fields), and nothing looks a leaf up in the log.
    A `<private>` span is stripped first (`strip_private`): it never reaches a record."""
    return _map_leaves(value, lambda s: redactor.text(strip_private(s)[0]).text)


def redact_event_data(
    kind: str, data: dict, redactor: Redactor, *, lookup_network: bool = True
) -> dict:
    """``data`` of an event of ``kind`` with its text redacted (a new dict).

    The declared text fields (`LOG_TEXT_FIELDS`) are redacted; so is every field that is not
    a known lookup (`LOG_VERBATIM_NAMES`, `LOG_VERBATIM_FIELDS`): unknown is not text-free.
    A `<private>` span is stripped from every string first, a lookup too. A lookup then keeps
    its bytes except a private address or host in it, `lookup_network`
    (`[session].redact_lookup_network`; bug Ba2df74d558); a field in `LOG_NO_NETWORK_FIELDS`
    skips that network pass and keeps its bytes otherwise."""
    text = LOG_TEXT_FIELDS.get(kind, ())
    out = {}
    for k, v in _clean_keys(list(data.items())):
        if k == "fields" and kind.startswith("def.") and isinstance(v, Mapping):
            out[k] = redact_def_fields(str(data.get("kind", "")), v, redactor)
        elif k not in text and (k in LOG_VERBATIM_NAMES or (kind, k) in LOG_VERBATIM_FIELDS):
            # A lookup keeps its bytes, except a `<private>` span: a value with no such tag
            # is returned as it came (`strip_private` is then the identity).
            kept = _map_leaves(v, lambda s: strip_private(s)[0])
            if (kind, k) in LOG_NO_NETWORK_FIELDS:
                out[k] = kept
            else:
                out[k] = network_leaves(kept) if lookup_network else kept
        else:
            out[k] = redact_leaves(v, redactor)
    return out
