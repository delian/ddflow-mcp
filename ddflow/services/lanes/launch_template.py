"""Lane templates and their approval (SW-launch, D-swarm-answers Q2 and Q6).

A template is data: harness + route + model + budget + trust tier + the weakest hook level it
accepts. The scheduler may launch a lane only from a template a PERSON approved at the template's
current digest: ``approval.check`` over the subject ``lane-template:<name>``. Any edit changes the
digest, so an edited template is not approved. Approval is a person's act (``approval.grant``
refuses under an agent identity); nothing here approves, and a template file cannot approve
itself: an ``approved`` key in a file is ignored and reported, never trusted.
"""

from __future__ import annotations

import difflib
import json
import math
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ...core.digest import content_digest
from .. import approval
from ..approvals.canon import Canon
from ..swarm import lanehooks as LH
from ..swarm import projectplugin as PP
from . import auth as AU
from . import codex_exec as CE
from . import confine as CONF
from . import prepare

PREFIX = "lane-template:"
HOOK_LEVELS = ("detect", "prevent")  # weakest first
_TEXT = ("harness", "route", "model", "family")
_NUM = ("trust", "budget_usd", "price_in", "price_out")
#: Optional launch fields of a descriptor-driven harness and their defaults. A field at its
#: default is left out of ``canonical``/``body``, so a template written before they existed
#: keeps its digest (and its approval).
_OPTIONAL: dict[str, Any] = {
    "autonomy": "",
    "effort": "",
    "max_turns": 0,
    "auth": AU.ROUTE,
    "full_access": False,
}


@dataclass(frozen=True)
class Template:
    name: str
    harness: str  #: any harness the launch can start: a registered one or one whose descriptor has [headless]
    route: str  #: a model-catalog route id
    family: str  #: model family (independence and per-family caps)
    model: str = ""  #: "" = the route's served model
    trust: int = 0  #: tier the lane holds
    budget_usd: float = (
        0.0  #: most one launch may be estimated to cost; the launch is refused above it
    )
    min_hooks: str = "detect"  #: weakest hook level accepted: detect | prevent
    kinds: tuple[str, ...] = ()  #: empty = any kind
    price_in: float | None = None  #: USD per million tokens, for the budget check; None = unknown
    price_out: float | None = None
    local: bool = False
    autonomy: str = ""  #: a profile id of the descriptor's [autonomy]; "" = its [headless].autonomy
    effort: str = (
        ""  #: the harness's effort setting ("" = not passed); needs [headless].effort_flag
    )
    max_turns: int = 0  #: most agent turns (0 = not passed); needs [headless].max_turns_flag
    #: how the lane authenticates: ``route`` (the route's key by env NAME, or keyless) or
    #: ``harness_login`` (the operator's consented, read-only login files; ``services/lanes/auth``)
    auth: str = AU.ROUTE
    #: run with the agent's own sandbox OFF, only in a linked git worktree (the explicit
    #: opt-in; only a harness in ``codex_exec.FULL_ACCESS_FLAGS`` supports it)
    full_access: bool = False

    def _data(self) -> dict[str, Any]:
        d = asdict(self)
        for k, default in _OPTIONAL.items():
            if d[k] == default:
                del d[k]
        if self.full_access:  # in the digest: an approval states the mode it approved
            said = content_digest(CONF.statement(), "sha256", length=8)
            d["confinement"] = f"{CONF.MODE} {said}"
        return d

    @property
    def subject(self) -> str:
        return PREFIX + self.name

    def canonical(self) -> str:
        return json.dumps(self._data(), sort_keys=True, separators=(",", ":"))

    def digest(self) -> str:
        return content_digest(self.canonical(), "sha256", length=16)

    def body(self) -> str:
        """What the operator reads before approving: one ``key = value`` line per field."""
        out = "".join(f"{k} = {json.dumps(v)}\n" for k, v in sorted(self._data().items()))
        if self.full_access:
            out += "".join(f"# still possible: {line}\n" for line in CONF.REMAINS)
        return out


@dataclass(frozen=True)
class Consent:
    """The template is not approved: nothing was started."""

    subject: str
    digest: str
    diff: str
    how: str


def launchable(harness: str, root: Path | None = None) -> str:
    """Why ``harness`` cannot be launched, or "" when it can (a registered extension, or a
    descriptor with a [headless] launch template). ``root`` is the project whose
    ``.ddflow/harnesses.d`` overrides count."""
    return prepare.why_not(harness, root)


def _harness_problems(t: Template, root: Path | None) -> list[str]:
    """Defects of the template's harness: not launchable, or fields its launch cannot honour."""
    if not t.harness:
        return []
    if why := launchable(t.harness, root):
        return [f"harness {t.harness!r} cannot be launched: {why}"]
    if (extra := _generic_only(t)) and _registered(t.harness):
        return [f"{', '.join(extra)} not supported by harness {t.harness!r}'s launch"]
    return [f"harness {t.harness!r}: {g}" for g in prepare.template_gaps(t.harness, t, root)]


def problems(t: Template, root: Path | None = None) -> list[str]:
    optional = {"model"} | ({"route"} if t.auth == AU.HARNESS_LOGIN else set())
    out = [f"{k} is empty" for k in ("name", *_TEXT) if k not in optional and not getattr(t, k)]
    if t.auth not in AU.AUTH_MODES:
        out.append(f"auth must be one of {list(AU.AUTH_MODES)}")
    if t.name and ("/" in t.name or any(c.isspace() for c in t.name)):
        out.append("name must not contain whitespace or a slash")
    if (t.name or "").startswith(
        (
            AU.GRANT_NAME,
            AU.REVOKE_NAME,
            LH.GRANT_NAME,
            LH.REVOKE_NAME,
            PP.GRANT_NAME,
            PP.REVOKE_NAME,
        )
    ):
        out.append(
            "name must not start with auth:, revoke-auth:, plugin:, revoke-plugin:, "
            "project-plugin: or revoke-project-plugin: "
            "(reserved for person consent routes)"
        )
    out += _harness_problems(t, root)
    out += _full_access_problems(t) if t.full_access else []
    if t.min_hooks not in HOOK_LEVELS:
        out.append(f"min_hooks must be one of {list(HOOK_LEVELS)}")
    if min(t.trust, t.budget_usd, t.price_in or 0, t.price_out or 0, t.max_turns) < 0:
        out.append("trust, budget_usd, max_turns and prices must not be negative")
    if t.budget_usd <= 0 and not t.local:
        out.append("a template that is not local needs a budget_usd above zero")
    return out


def _full_access_problems(t: Template) -> list[str]:
    out = []
    if t.harness not in CE.FULL_ACCESS_FLAGS:
        out.append(f"full_access is not supported for harness {t.harness!r}")
    if t.autonomy:
        out.append("full_access replaces the autonomy profile: set one of the two")
    return out


def _generic_only(t: Template) -> list[str]:
    """The descriptor-driven launch fields the template sets (autonomy, effort, max_turns, auth)."""
    return [k for k, default in _OPTIONAL.items() if getattr(t, k) != default]


def _registered(harness: str) -> bool:
    return prepare.is_registered(harness)


def consent(t: Template) -> Consent:
    """The diff (the template as an added file) and what a person runs to approve it."""
    lines = t.body().splitlines(keepends=True)
    diff = "".join(difflib.unified_diff([], lines, "/dev/null", f"templates/{t.name}"))
    how = (
        f"Launching lanes from template {t.name!r} needs a person's approval, once per template and "
        f"digest: `ddflow lanes approve {t.name}` records the approval at the template's current "
        f"digest {t.digest()}, then re-run. An agent never approves it."
    )
    if t.full_access:
        how += f" The approval is of an {CONF.statement()}."
    return Consent(t.subject, t.digest(), diff, how)


def approved(state: Any, t: Template) -> approval.Verdict:
    return approval.check(state, t.subject, t.digest())


#: The gated verb an agent spends a person's approval of ONE template on (`approvals/sites`).
VERB = "lanes.approve_template"


def canon(agent: str, t: Template) -> Canon:
    """The canonical command of approving ``t`` as it is now: the arguments are what the person
    reads in the request (harness, route, family, budget, trust, auth), the state its digest,
    so an approval of one digest cannot be spent on an edited template."""
    return Canon(
        verb=VERB,
        agent=agent,
        target=t.name,  # a template is no queue item: `item` stays empty
        args={
            "harness": t.harness,
            "route": t.route,
            "family": t.family,
            "model": t.model or "the route's",
            "budget_usd": f"{t.budget_usd:g}",
            "trust": str(t.trust),
            "auth": t.auth,
            **(
                {"full_access": f"the agent's own sandbox is OFF. {CONF.statement()}"}
                if t.full_access
                else {}
            ),
            "template_digest": t.digest(),
        },
        state=t.digest(),
    )


def approve(
    log: Any,
    t: Template,
    *,
    requested_agent: str = "",
    note: str = "",
    proxy: dict[str, Any] | None = None,
) -> approval.Approval:
    """A PERSON approves the template as it is now. Raises ``ApprovalRefused`` under an agent,
    unless it carries ``proxy``: the stamp of the person's approval of exactly this template
    that the agent spent (`approvals.consume.operator_gate` on `canon`)."""
    return approval.grant(
        log, t.subject, t.digest(), note=note, requested_agent=requested_agent, proxy=proxy
    )


def _bad_type(raw: dict[str, Any]) -> str:
    """The first field of ``raw`` that has the wrong type or a non-finite number, or ""."""
    for k in (*_TEXT, "min_hooks", "autonomy", "effort", "auth"):
        if k in raw and not isinstance(raw[k], str):
            return f"{k} must be text"
    for k in _NUM:
        v = raw.get(k)
        if v is not None and (
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
        ):
            return f"{k} must be a finite number"
    mt = raw.get("max_turns")
    if mt is not None and (isinstance(mt, bool) or not isinstance(mt, int)):
        return "max_turns must be a whole number"
    if bad := next(
        (k for k in ("local", "full_access") if not isinstance(raw.get(k, False), bool)), ""
    ):
        return f"{bad} must be true or false"
    kinds = raw.get("kinds", [])
    if not isinstance(kinds, list) or not all(isinstance(x, str) for x in kinds):
        return "kinds must be a list of text"
    return ""


def _row(
    name: str, raw: dict[str, Any], root: Path | None = None
) -> tuple[Template | None, list[str]]:
    notes: list[str] = []
    if "approved" in raw:
        notes.append(f"{name}: the `approved` key is ignored; approval is a person's event")
    known = set(Template.__dataclass_fields__)
    if unknown := sorted(set(raw) - known - {"approved"}):
        return None, [*notes, f"{name}: unknown key(s) {unknown}"]
    if bad := _bad_type(raw):
        return None, [*notes, f"{name}: {bad}"]
    kw = {k: v for k, v in raw.items() if k in known and k != "name"}
    if "kinds" in kw:
        kw["kinds"] = tuple(kw["kinds"])
    for req in ("harness", "route", "family"):
        kw.setdefault(req, "")  # a missing field is reported by `problems`, not a crash
    t = Template(name=name, **kw)
    if bad := problems(t, root):
        return None, [*notes, *(f"{name}: {b}" for b in bad)]
    return t, notes


def _lexical(path: Path) -> Path:
    """``path`` made absolute with ``.`` and ``..`` collapsed by name only: a symlinked
    ``.ddflow`` is kept (nothing is resolved)."""
    parts: list[str] = []
    for part in Path(path).absolute().parts[1:]:
        if part == "..":
            if parts:
                parts.pop()
        elif part != ".":
            parts.append(part)
    return Path(Path(path).absolute().anchor, *parts)


def project_of(path: Path) -> Path | None:
    """The project a templates file belongs to: the nearest ancestor holding a ``.ddflow``
    directory (the default file lives in ``.ddflow/local``), or None."""
    for parent in _lexical(path).parents:
        if (parent / ".ddflow").is_dir():
            return parent
    return None


def load(path: Path, root: Path | None = None) -> tuple[dict[str, Template], list[str]]:
    """``[template.<name>]`` tables of a TOML file. Returns the valid templates and one note per
    defect (a missing file is no templates and no note: launching is then simply unavailable).
    ``root`` is the project whose descriptor overrides name the launchable harnesses (default:
    the project the file sits in)."""
    path = Path(path)
    if not path.is_file():
        return {}, []
    root = root or project_of(path)
    try:
        doc = tomllib.loads(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return {}, [f"{path.name}: cannot be read: {e}"]
    out: dict[str, Template] = {}
    notes: list[str] = []
    tables = doc.get("template", {})
    if not isinstance(tables, dict):
        return {}, [f"{path.name}: `template` must hold [template.<name>] tables"]
    for name, raw in tables.items():
        t, n = _row(name, raw if isinstance(raw, dict) else {}, root)
        notes += n
        if t is not None:
            out[name] = t
    return out, notes
