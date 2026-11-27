"""The personal-data and payment-data detectors (PD-commit-scan): data, not code.

ONE registry of detectors, shared by the commit/push/ci scan and the planned trace scrub
(RE-scrub) and publish scan (KB-publish), so none grows its own list. A detector is a row of
the rules file (``templates/scan/pii_rules.toml``, then a project's ``.ddflow/pii_rules.toml``
over it): an id, a group, a regular expression, the name of a checksum validator, an action
(``block`` or ``warn``) and whether it is on. The validators are the code: a pattern alone
would flag every 16-digit number, so a card number must pass the Luhn checksum AND sit in a
known issuer range, an IBAN its mod-97 check, a national identifier its own checksum.

A finding never carries the matched value: only its mask (at most the first and last two
characters). Not even its digest: beside the mask, a digest lets a reader guess the hidden
digits of a low-entropy value. The digest is only matched against allowlist entries
(lesson L59fcab8ff8, r-secrets).
Names and street addresses are NOT detected: without a model they are mostly false positives.

Pure: ``re``, ``fnmatch``, the TOML and digest adapters, `core.registry` and `core.unidiff` only.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from fnmatch import fnmatchcase
from itertools import islice
from typing import Any

from ..adapters import toml as T
from ..adapters.digest import hasher
from .registry import Registry
from .unidiff import parse_section, sections

ACTIONS = ("warn", "block")  #: in rising order: a later layer may only move a detector up
GROUPS = ("card", "iban", "national_id", "contact")


class PiiRulesError(ValueError):
    """A rules file that is not one, or a layer that tries to loosen a rule."""


# --- validators -----------------------------------------------------------------------------

#: The fixed facts of each format, named once: lengths, ranges, offsets.
CARD_DIGITS = (12, 19)  #: a card number's digit count, shortest to longest
SSN_DIGITS = 9
SSN_FIRST_UNISSUED_AREA = 900  #: areas 900-999 were never issued (nor 000 or 666)
EGN_DIGITS = 10
EGN_MONTH_1800S, EGN_MONTH_2000S = 20, 40  #: added to the month for those centuries
DE_TAX_ID_DIGITS = 11
BSN_DIGITS = 9
PHONE_DIGITS = (8, 15)  #: E.164 digits, country code included
NANP_DIGITS = 11  #: 1 + area + exchange + line
MASK_MIN_LEN = 8  #: shorter values show nothing at all
LUHN_DOUBLE_MAX = 4  #: a doubled digit above this has 9 taken off


def _digits(s: str) -> str:
    return "".join(c for c in s if c.isdigit())


def luhn(digits: str) -> bool:
    """The Luhn (mod 10) checksum of a string of digits."""
    total = 0
    for i, c in enumerate(reversed(digits)):
        d = int(c)
        if i % 2:
            d = d * 2 - 9 if d > LUHN_DOUBLE_MAX else d * 2
        total += d
    return bool(digits) and total % 10 == 0


#: Issuer ranges (IIN prefixes as inclusive ranges over the first 1-6 digits) and the lengths
#: each issues: a Luhn-valid number outside every range is not a card number.
_ISSUERS: tuple[tuple[int, int, int, tuple[int, ...]], ...] = (
    # (prefix length, low, high, lengths)
    (1, 4, 4, (13, 16, 19)),  # Visa
    (2, 51, 55, (16,)),  # Mastercard
    (4, 2221, 2720, (16,)),  # Mastercard 2-series
    (2, 34, 34, (15,)),  # American Express
    (2, 37, 37, (15,)),
    (4, 6011, 6011, (16, 17, 18, 19)),  # Discover
    (3, 644, 649, (16, 17, 18, 19)),
    (2, 65, 65, (16, 17, 18, 19)),
    (4, 3528, 3589, (16, 17, 18, 19)),  # JCB
    (3, 300, 305, (14, 15, 16, 17, 18, 19)),  # Diners Club
    (2, 36, 36, (14, 15, 16, 17, 18, 19)),
    (2, 38, 39, (16, 17, 18, 19)),
    (2, 62, 62, (16, 17, 18, 19)),  # UnionPay
    (2, 50, 50, (12, 13, 14, 15, 16, 17, 18, 19)),  # Maestro
    (2, 56, 58, (12, 13, 14, 15, 16, 17, 18, 19)),
    (2, 67, 67, (12, 13, 14, 15, 16, 17, 18, 19)),
)


def card(s: str) -> bool:
    """A payment card number: 12-19 digits, the Luhn checksum, and a known issuer range."""
    d = _digits(s)
    if not CARD_DIGITS[0] <= len(d) <= CARD_DIGITS[1] or not luhn(d):
        return False
    return any(lo <= int(d[:n]) <= hi and len(d) in lengths for n, lo, hi, lengths in _ISSUERS)


#: IBAN lengths of the countries most seen; an IBAN of another country must still pass mod 97.
_IBAN_LENGTH = {
    "AT": 20, "BE": 16, "BG": 22, "CH": 21, "CY": 28, "CZ": 24, "DE": 22, "DK": 18, "EE": 20,
    "ES": 24, "FI": 18, "FR": 27, "GB": 22, "GR": 27, "HR": 21, "HU": 28, "IE": 22, "IT": 27,
    "LT": 20, "LU": 20, "LV": 21, "MT": 31, "NL": 18, "NO": 15, "PL": 28, "PT": 25, "RO": 24,
    "SE": 24, "SI": 19, "SK": 24,
}  # fmt: skip


def iban(s: str) -> bool:
    """An IBAN: two letters, two check digits, the national length where known, mod 97 == 1."""
    v = re.sub(r"\s+", "", s).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", v):
        return False
    if (want := _IBAN_LENGTH.get(v[:2])) is not None and len(v) != want:
        return False
    moved = v[4:] + v[:4]
    return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1


def us_ssn(s: str) -> bool:
    """A US SSN shape with the never-issued ranges excluded (area 000, 666, 900-999; group 00;
    serial 0000)."""
    d = _digits(s)
    if len(d) != SSN_DIGITS:
        return False
    area, group, serial = int(d[:3]), int(d[3:5]), int(d[5:])
    return area not in (0, 666) and area < SSN_FIRST_UNISSUED_AREA and group != 0 and serial != 0


def bg_egn(s: str) -> bool:
    """A Bulgarian EGN: a real birth date (month +20 for the 1800s, +40 for the 2000s) and the
    weighted mod-11 check digit."""
    d = _digits(s)
    if len(d) != EGN_DIGITS:
        return False
    yy, mm, dd = int(d[:2]), int(d[2:4]), int(d[4:6])
    if mm > EGN_MONTH_2000S:
        century, month = 2000, mm - EGN_MONTH_2000S
    elif mm > EGN_MONTH_1800S:
        century, month = 1800, mm - EGN_MONTH_1800S
    else:
        century, month = 1900, mm
    try:
        date(century + yy, month, dd)
    except ValueError:
        return False
    total = sum(int(c) * w for c, w in zip(d[:9], (2, 4, 8, 5, 10, 9, 7, 3, 6), strict=True))
    return total % 11 % 10 == int(d[9])


def de_tax_id(s: str) -> bool:
    """A German tax identification number (Steuer-IdNr): 11 digits, no leading 0, one digit
    repeated two or three times in the first ten, and the ISO 7064 MOD 11,10 check digit."""
    d = _digits(s)
    if len(d) != DE_TAX_ID_DIGITS or d[0] == "0":
        return False
    repeated = [n for n in Counter(d[:10]).values() if n > 1]
    if repeated not in ([2], [3]):  # exactly one digit repeats, two or three times
        return False
    product = 10
    for c in d[:10]:
        total = (int(c) + product) % 10 or 10
        product = total * 2 % 11
    return (11 - product) % 10 == int(d[10])


def fr_insee(s: str) -> bool:
    """A French social security number (NIR): 13 characters (Corsica 2A/2B allowed) and a key
    that is 97 minus the number mod 97."""
    v = re.sub(r"\s+", "", s).upper()
    if not re.fullmatch(r"[12]\d{4}(?:\d{2}|2A|2B)\d{6}\d{2}", v):
        return False
    body = v[:13].replace("2A", "19").replace("2B", "18")
    return 97 - int(body) % 97 == int(v[13:])


_DNI_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"


def es_dni_nie(s: str) -> bool:
    """A Spanish DNI (8 digits + letter) or NIE (X/Y/Z + 7 digits + letter): the letter is the
    number mod 23 in the official table."""
    v = re.sub(r"[\s-]+", "", s).upper()
    if re.fullmatch(r"[XYZ]\d{7}[A-Z]", v):
        v = str("XYZ".index(v[0])) + v[1:]
    if not re.fullmatch(r"\d{8}[A-Z]", v):
        return False
    return _DNI_LETTERS[int(v[:8]) % 23] == v[8]


_CF_ODD = dict(zip("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                   [1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 2, 4,
                    18, 20, 11, 3, 6, 8, 12, 14, 16, 10, 22, 25, 24, 23], strict=True))  # fmt: skip


def it_codice_fiscale(s: str) -> bool:
    """An Italian codice fiscale: the 16-character shape and its check letter."""
    v = s.strip().upper()
    if not re.fullmatch(r"[A-Z]{6}\d{2}[ABCDEHLMPRST]\d{2}[A-Z]\d{3}[A-Z]", v):
        return False
    total = 0
    for i, c in enumerate(v[:15]):
        if i % 2 == 0:  # odd positions, counting from 1
            total += _CF_ODD[c]
        else:
            total += int(c) if c.isdigit() else ord(c) - ord("A")
    return chr(ord("A") + total % 26) == v[15]


def nl_bsn(s: str) -> bool:
    """A Dutch BSN: 9 digits passing the 11-proof (weights 9..2 and -1)."""
    d = _digits(s)
    if len(d) != BSN_DIGITS or d == "0" * BSN_DIGITS:
        return False
    total = sum(int(c) * w for c, w in zip(d[:8], range(9, 1, -1), strict=True)) - int(d[8])
    return total % 11 == 0


#: Domains reserved for documentation and tests (RFC 2606, 6761): never a person's address.
_RESERVED_DOMAINS = ("example.com", "example.org", "example.net")
_RESERVED_TLDS = (".example", ".test", ".invalid", ".localhost", ".local")


def email(s: str) -> bool:
    """An email address that is not at a reserved documentation or test domain."""
    domain = s.rsplit("@", 1)[-1].lower().rstrip(".")
    if domain in _RESERVED_DOMAINS or domain == "localhost":
        return False
    return not domain.endswith(_RESERVED_TLDS) and not any(
        domain.endswith("." + r) for r in _RESERVED_DOMAINS
    )


def phone(s: str) -> bool:
    """An international (E.164) phone number: + and 8 to 15 digits, not a fictional 555-01xx."""
    d = _digits(s)
    if not PHONE_DIGITS[0] <= len(d) <= PHONE_DIGITS[1] or d[0] == "0":
        return False
    # NANP fiction: 1, any area code, exchange 555, line 0100-0199
    return not (len(d) == NANP_DIGITS and d[0] == "1" and d[4:7] == "555" and d[7:9] == "01")


#: validator name -> function; a rules row names one ("" = the pattern alone decides).
VALIDATORS: dict[str, Callable[[str], bool]] = {
    "card": card,
    "iban": iban,
    "us_ssn": us_ssn,
    "bg_egn": bg_egn,
    "de_tax_id": de_tax_id,
    "fr_insee": fr_insee,
    "es_dni_nie": es_dni_nie,
    "it_codice_fiscale": it_codice_fiscale,
    "nl_bsn": nl_bsn,
    "email": email,
    "phone": phone,
}


# --- rules ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Detector:
    id: str
    group: str
    pattern: str
    validator: str = ""
    action: str = "block"
    enabled: bool = True
    country: str = ""
    summary: str = ""
    #: a regex that must also match the same line (a keyword such as EGN or BSN), for a bare
    #: digit shape that would otherwise flag ordinary numbers; "" = none needed
    context: str = ""

    def compiled(self) -> re.Pattern[str]:
        return re.compile(self.pattern)


@dataclass(frozen=True)
class Allow:
    """One allowlist entry: an exact value digest or a path glob, with why and since when."""

    reason: str
    since: str
    digest: str = ""
    path: str = ""


@dataclass
class Rules:
    detectors: Registry[Detector]
    allow: list[Allow] = field(default_factory=list)

    def active(self, groups: Iterable[str] = ()) -> list[Detector]:
        """The enabled detectors, in id order, narrowed to ``groups`` when given."""
        want = set(groups)
        return sorted(
            (
                d
                for d in self.detectors.values_list()
                if d.enabled and (not want or d.group in want)
            ),
            key=lambda d: d.id,
        )


#: A line with a word, a digit, a symbol and spaces: a pattern that matches zero-width anywhere
#: in it matches zero-width in ordinary text too.
_ZERO_WIDTH_PROBE = " Aa 0+ 12 345678 AB12cd x@y.z -_.,;:() \n"

_DETECTOR_KEYS = {
    "id", "group", "pattern", "validator", "action", "enabled", "country", "summary", "context",
}  # fmt: skip


def _detector(n: int, raw: Any) -> Detector:
    where = f"detector #{n}"
    if not isinstance(raw, dict):
        raise PiiRulesError(f"{where} must be a table")
    if bad := sorted(set(raw) - _DETECTOR_KEYS):
        raise PiiRulesError(f"{where}: unknown key(s) {', '.join(bad)}")
    if not isinstance(raw.get("pattern"), str):
        raise PiiRulesError(f"{where}: pattern is a string (a regex)")
    did = raw.get("id")
    if not isinstance(did, str) or not did.strip():
        raise PiiRulesError(f"{where} needs an id")
    det = Detector(
        id=did.strip(),
        group=str(raw.get("group", "")),
        pattern=str(raw.get("pattern", "")),
        validator=str(raw.get("validator", "")),
        action=str(raw.get("action", "block")),
        enabled=raw.get("enabled", True),
        country=str(raw.get("country", "")),
        summary=str(raw.get("summary", "")),
        context=str(raw.get("context", "")),
    )
    if det.group not in GROUPS:
        raise PiiRulesError(f"detector {det.id!r}: group is one of {', '.join(GROUPS)}")
    if det.action not in ACTIONS:
        raise PiiRulesError(f"detector {det.id!r}: action is warn or block")
    if not isinstance(det.enabled, bool):
        raise PiiRulesError(f"detector {det.id!r}: enabled is true or false")
    if det.validator and det.validator not in VALIDATORS:
        raise PiiRulesError(f"detector {det.id!r}: unknown validator {det.validator!r}")
    try:
        rx = det.compiled()
        # a zero-width match anywhere (``\b``, a lookahead) would flag every line
        zero_width = any(m.end() == m.start() for m in rx.finditer(_ZERO_WIDTH_PROBE))
        re.compile(det.context)
    except re.error as exc:
        raise PiiRulesError(f"detector {det.id!r}: pattern is not a regex: {exc}") from None
    if not det.pattern or zero_width:
        raise PiiRulesError(f"detector {det.id!r}: pattern must not match the empty string")
    return det


def _tightened(old: Detector, new: Detector, layer: int) -> Detector:
    """``new`` over ``old`` from a later layer: it may switch a detector on or raise warn to
    block, never the reverse, and never swap its pattern or validator for a looser one."""
    if old.enabled and not new.enabled:
        raise PiiRulesError(
            f"layer {layer} turns detector {old.id!r} off: a layer may only tighten"
        )
    if ACTIONS.index(new.action) < ACTIONS.index(old.action):
        raise PiiRulesError(
            f"layer {layer} lowers detector {old.id!r} to warn: a layer may only tighten"
        )
    if new.group != old.group:
        raise PiiRulesError(
            f"layer {layer} moves detector {old.id!r} to group {new.group!r}: add a new detector instead"
        )
    if (new.pattern, new.validator, new.context) != (old.pattern, old.validator, old.context):
        raise PiiRulesError(
            f"layer {layer} changes detector {old.id!r}'s pattern or validator: add a new detector instead"
        )
    return new


def _allow(n: int, raw: Any) -> Allow:
    where = f"allow #{n}"
    if not isinstance(raw, dict):
        raise PiiRulesError(f"{where} must be a table")
    if bad := sorted(set(raw) - {"digest", "path", "reason", "since"}):
        raise PiiRulesError(f"{where}: unknown key(s) {', '.join(bad)}")
    digest, path = str(raw.get("digest", "")), str(raw.get("path", ""))
    if bool(digest) == bool(path):
        raise PiiRulesError(f"{where}: give exactly one of digest or path")
    reason, since = str(raw.get("reason", "")).strip(), str(raw.get("since", "")).strip()
    if not reason or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        raise PiiRulesError(f"{where}: needs a reason and a since date (YYYY-MM-DD)")
    return Allow(reason, since, digest, path)


def parse(*texts: str) -> Rules:
    """The rules in ``texts``, the packaged layer first: a later layer adds detectors and allow
    entries, and may tighten (switch on, raise to block) a detector it repeats, never loosen."""
    found: dict[str, Detector] = {}
    allow: list[Allow] = []
    for layer, text in enumerate(texts):
        try:
            raw = T.DEFAULT.loads(text)
        except T.TomlError as exc:
            raise PiiRulesError(f"rules layer {layer} is not TOML: {exc}") from None
        if bad := sorted(set(raw) - {"detector", "allow"}):
            raise PiiRulesError(f"rules layer {layer}: unknown key(s) {', '.join(bad)}")
        for key in ("detector", "allow"):
            if not isinstance(raw.get(key, []), list):
                raise PiiRulesError(f"rules layer {layer}: {key} is an array of tables ([[{key}]])")
        for i, entry in enumerate(raw.get("detector", []), 1):
            det = _detector(i, entry)
            found[det.id] = _tightened(found[det.id], det, layer) if det.id in found else det
        allow.extend(_allow(i, entry) for i, entry in enumerate(raw.get("allow", []), 1))
    reg: Registry[Detector] = Registry("pii detector", key=lambda d: d.id)
    for det in found.values():
        reg.register(det)
    return Rules(reg, allow)


# --- scanning -------------------------------------------------------------------------------


def digest(value: str) -> str:
    """The allowlist digest of a matched value (its normalised form): a sha256, cut to 16 hex.
    Never shown in a finding (with the mask it would unmask a low-entropy value).
    A low-entropy value (a card number) is guessable from it: allowlist test values, remove real ones."""
    norm = re.sub(r"[\s-]+", "", value).upper()
    return hasher(("ddflow-pii:" + norm).encode()).hexdigest()[:16]


def mask(value: str) -> str:
    """What a finding may show of a value: at most its first and last two characters."""
    v = value.strip()
    return f"{v[:2]}…{v[-2:]}" if len(v) >= MASK_MIN_LEN else "…"


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    detector: str
    group: str
    action: str
    masked: str
    allowed: str = ""  #: the allowlist reason when an entry covers it ("" = not allowed)


def scan_line(text: str, rules_active: list[Detector]) -> Iterator[tuple[Detector, str]]:
    """Each (detector, matched value) in one line of text whose validator accepts it."""
    for det in rules_active:
        if det.context and not re.search(det.context, text):
            continue
        check = VALIDATORS.get(det.validator)
        rx, pos, retries = det.compiled(), 0, 0
        while (m := rx.search(text, pos)) is not None:
            if not m.group(0):  # zero-width on real text: the detector is broken, not quiet
                raise PiiRulesError(
                    f"detector {det.id!r} matched the empty string: its pattern is zero-width"
                )
            value = _accepted(m.group(0), check)
            if value:
                yield det, value
            # resume after what was accepted (a greedy match may span two values); after a
            # rejected match, at its next token, so a value it swallowed gets its own try
            if value:
                pos = m.start() + len(value)
            elif (
                retries < MAX_CANDIDATE_TOKENS
            ):  # bounded: a long greedy match is not rescanned per token
                retries += 1
                first = _TOKEN.search(m.group(0))
                pos = m.start() + max(first.end() if first else 0, 1)
            else:
                pos = max(m.end(), m.start() + 1)


#: The most whole-token prefixes a candidate is tried with after the full match: above the most
#: tokens any shipped value can span (a 19-digit card with every digit separated; a 34-character
#: IBAN spaced out), so a pattern that spans a long line costs a bounded number of checks.
MAX_CANDIDATE_TOKENS = 40
_TOKEN = re.compile(r"[^ \t]+")


def _accepted(value: str, check: Callable[[str], bool] | None) -> str:
    """``value``, or its longest prefix of whole space-separated tokens that ``check`` accepts;
    "" for none. A greedy pattern can absorb a following word or a second value (an IBAN then
    ``EUR``, two IBANs on one line), which would fail the checksum and hide a real value. Bounded
    by `MAX_CANDIDATE_TOKENS` tries whatever the match length."""
    if not value:
        return ""
    if check is None or check(value):  # the whole match first, whatever its length
        return value
    # where each whole-token prefix ends (tokens split on spaces or tabs), found once
    ends = [m.end() for m in islice(_TOKEN.finditer(value), MAX_CANDIDATE_TOKENS)]
    for end in reversed(ends):
        cand = value[:end]
        if cand and check(cand):
            return cand
    return ""


def _allowed(rules: Rules, path: str, dig: str) -> str:
    for a in rules.allow:
        if (a.digest and a.digest == dig) or (a.path and fnmatchcase(path, a.path)):
            return f"{a.reason} (since {a.since})"
    return ""


def scan(
    units: Iterable[tuple[str, int, str]], rules: Rules, groups: Iterable[str] = ()
) -> list[Finding]:
    """The findings in ``units`` (path, line number, text), in path/line/detector order."""
    active = rules.active(groups)
    out: list[Finding] = []
    for path, line, text in units:
        for det, value in scan_line(text, active):
            dig = digest(value)  # matched against the allowlist, never put in the finding
            out.append(
                Finding(
                    path,
                    line,
                    det.id,
                    det.group,
                    det.action,
                    mask(value),
                    _allowed(rules, path, dig),
                )
            )
    return sorted(out, key=lambda f: (f.path, f.line, f.detector))


def blocking(findings: Iterable[Finding]) -> list[Finding]:
    """The findings that stop a commit: action block and no allowlist entry."""
    return [f for f in findings if f.action == "block" and not f.allowed]


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def added_lines(diff: str) -> Iterator[tuple[str, int, str]]:
    """(path, line number, text) of every ADDED line of a unified diff: a scan of a change
    looks at what it adds, not at what it removes."""
    for section in sections(diff):
        path = parse_section(section).path
        line = 0
        for raw in section.split("\n"):
            if m := _HUNK.match(raw):
                line = int(m.group(1))
            elif line and raw.startswith("+"):  # inside a hunk even '+++' is content
                yield path, line, raw[1:]
                line += 1
            elif line and raw.startswith(" "):
                line += 1
