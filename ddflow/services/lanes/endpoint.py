"""A route (harness x model x endpoint) as data, rendered into a lane-PRIVATE provider block.

The endpoint is a catalog route (`modelreg`: shipped rows plus the git-ignored
`.ddflow/local/models.toml`): ``endpoint`` fact (kind, base_url, api_key_env NAME, served
model) and the facts ``window``, ``max_output``, ``tool_call``, ``streaming``, ``concurrency``.
No second registry. The block goes under the lane's private HOME (``<home>/.config/kilo`` or
``.../opencode``), never into the project: kilo refuses ``{env:NAME}`` in project config, and a
project file would leak an address. Keys travel by env NAME only; no value is read here.
A tool-call capability that is not believable refuses the launch (research
R-swarm-heterogeneous-lanes: unproven tool calls mean unqualified, not piloted).
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import templates as _tpl
from ...infra import paths
from .. import facts, modelreg, review_keys
from ..lane_driver import Result, unavailable

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: scheme://host[:port][/path]: no userinfo, query, fragment or whitespace anywhere
_URL = re.compile(r"https?://[^/@?#\s]+(/[^@?#\s]*)?")
_DATA = "harness-provider.toml"
_FACT_KEYS = ("window", "max_output", "tool_call", "streaming", "concurrency")
#: A provider id inside the lane's config: fixed prefix, so it never shadows a built-in one.
PROVIDER_PREFIX = "ddflow-"


@dataclass(frozen=True)
class Endpoint:
    route: str
    base_url: str
    model: str  #: the id the server serves
    api_key_env: str = ""  #: env NAME; "" = a keyless local server
    window: int | None = None
    max_output: int | None = None
    tool_call: bool = False  #: believable (verified/documented) and true
    streaming: bool | None = None
    concurrency: int | None = None  #: parallel requests the endpoint takes (scheduler cap)
    free: bool = False  #: class local: price zero
    api_key_file: str = ""  #: key file PATH (machine-local routes); the value never enters a config

    @property
    def provider(self) -> str:
        return PROVIDER_PREFIX + self.route

    def __repr__(self) -> str:  # the address is local-layer data: keep it out of logs
        return f"Endpoint(route={self.route!r}, model={self.model!r}, key_env={self.api_key_env!r})"


def layout(harness: str) -> dict[str, Any] | None:
    """`{dir, file, schema, template, <facts>}` of a harness that takes a private provider block."""
    doc = tomllib.loads((paths.package_dir() / "models" / "routes" / _DATA).read_text("utf-8"))
    return doc.get("harness", {}).get(harness)


#: Keys of the private config the provider block itself owns: a `settings` row may not set them.
_OWN_KEYS = ("$schema", "provider", "model", "mcp", "instructions")


def settings(lay: dict[str, Any] | None) -> dict[str, Any]:
    """The top-level keys a harness's row gives every lane's private config (`settings`), e.g.
    ``share = "disabled"``: data, so another key or another harness is an edit of that row."""
    got = (lay or {}).get("settings", {})
    return dict(got) if isinstance(got, dict) else {}


def _settings_problems(hid: str, row: dict[str, Any]) -> list[str]:
    got = row.get("settings", {})
    if not isinstance(got, dict):
        return [f"harness.{hid}.settings must be a table of config keys"]
    return [
        f"harness.{hid}.settings.{k}: the provider block writes that key itself"
        for k in got
        if k in _OWN_KEYS
    ]


def data_problems() -> list[str]:
    """Defects of the shipped harness-provider facts (shared fact checker)."""
    doc = tomllib.loads((paths.package_dir() / "models" / "routes" / _DATA).read_text("utf-8"))
    out = []
    for hid, row in doc.get("harness", {}).items():
        out += _settings_problems(hid, row)
        for key, node in row.items():
            if facts.is_fact(node):
                out += facts.problems(f"harness.{hid}.{key}", node, doc.get("sources", {}))
    return out


def _val(cat: modelreg.Catalog, model: str, key: str, route: str) -> Any:
    return modelreg.read(cat, model, key, route=route).value


def _route_basics(
    row: dict[str, Any] | None, route: str, model: str
) -> tuple[str, str, str] | Result:
    """(base_url, key env name, served model) of an endpoint row, or what is wrong with it."""
    node = (row or {}).get("endpoint")
    v = node.get("v") if isinstance(node, dict) else None
    if not isinstance(v, dict) or v.get("kind") != "openai":
        return unavailable(f"route {route!r} is not an OpenAI-compatible endpoint")
    got = [v.get(k, "") for k in ("base_url", "api_key_env", "model")]
    if not all(isinstance(x, str) for x in got):
        return unavailable(f"route {route!r}: base_url, api_key_env and model must be strings")
    url, key, served = got[0], got[1], model or got[2]
    if not _URL.fullmatch(url):
        return unavailable(
            f"route {route!r}: base_url missing, or carries credentials, a query or a fragment"
        )
    if not served:
        return unavailable(f"route {route!r}: no served model id (set endpoint.model)")
    if key and not _ENV_NAME.fullmatch(key):
        return unavailable(f"route {route!r}: api_key_env must be a variable NAME, not a value")
    return url, key, served


def _key_file(row: dict[str, Any] | None) -> str:
    """The route's ``api_key_file`` PATH (a string, or ``""``)."""
    node = (row or {}).get("endpoint")
    v = node.get("v") if isinstance(node, dict) else None
    path = v.get("api_key_file", "") if isinstance(v, dict) else ""
    return path if isinstance(path, str) else ""


def _int(x: Any) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def resolve(
    cat: modelreg.Catalog, route: str, model: str = "", *, require_tools: bool = True
) -> Endpoint | Result:
    """The route as an `Endpoint`, or an `unavailable` Result saying what is missing."""
    if route not in cat.route:
        return unavailable(f"no route {route!r} in the catalog")
    basics = _route_basics(cat.route[route], route, model)
    if isinstance(basics, Result):
        return basics
    url, key, served = basics
    f = {k: _val(cat, served, k, route) for k in _FACT_KEYS}
    if require_tools and f["tool_call"] is not True:
        return unavailable(
            f"route {route!r}/{served}: tool calls are not verified; run the live probe "
            "(needs the operator's consent) and record tool_call as verified"
        )
    return Endpoint(
        route,
        url,
        served,
        key,
        _int(f["window"]),
        _int(f["max_output"]),
        f["tool_call"] is True,
        f["streaming"] if isinstance(f["streaming"], bool) else None,
        _int(f["concurrency"]),
        _val(cat, served, "price_in", route) == 0,
        _key_file(cat.route[route]),
    )


def render(ep: Endpoint, harness: str) -> str | Result:
    """The provider block as JSON text for ``harness`` (opencode or kilo)."""
    lay = layout(harness)
    if lay is None:
        return unavailable(f"harness {harness!r} has no private provider layout")

    env = _tpl.DEFAULT
    text = env.render_from(
        paths.package_dir() / "templates",
        lay["template"],
        schema=lay["schema"],
        provider=ep.provider,
        name=f"ddflow lane {ep.route}",
        base_url=ep.base_url,
        api_key_env=ep.api_key_env,
        model=ep.model,
        tool_call=ep.tool_call,
        window=ep.window,
        max_output=ep.max_output,
        settings=settings(lay),
        only_key=lay.get("only_provider_key", ""),
    )
    json.loads(text)  # a template defect is an error here, not in the harness
    return text


def write_private(ep: Endpoint, harness: str, home: Path) -> Path | Result:
    """Write the block to ``<home>/<dir>/<file>`` (0600) and return the path. ``home`` is the
    lane's private home (``LaunchSpec.home``); it must not be inside a git work tree root's
    tracked project config, which is the caller's directory, not this one."""
    lay, text = layout(harness), render(ep, harness)
    if isinstance(text, Result) or lay is None:
        return text if isinstance(text, Result) else unavailable(f"no layout for {harness!r}")
    target = home / lay["dir"] / lay["file"]
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)  # a pre-existing file keeps its old mode otherwise
        fh.write(text)
    return target


def launch_env(
    ep: Endpoint, got: review_keys.KeyResult | None = None, names: tuple[str, ...] = ()
) -> dict[str, str]:
    """`LaunchSpec.env` for the key: child variable -> SOURCE NAME (the value is read live
    at launch, so a revoked variable refuses the launch instead of running stale). A key held
    in a FILE has no source env name: its value travels only in `secret_env`, and `env` asks
    for nothing live (the launcher refuses a missing source name, which would wrongly refuse
    a file key whose variable is unset). ``names`` are the agent's own key variables
    (``[headless].key_env``): the key goes under them ONLY; empty = the route's own name."""
    if not ep.api_key_env:
        return {}
    got = got if got is not None else resolve_key(ep)
    if got.source == "file":
        return {}
    return dict.fromkeys(names or (ep.api_key_env,), ep.api_key_env)


def secret_env(
    ep: Endpoint, got: review_keys.KeyResult | None = None, names: tuple[str, ...] = ()
) -> dict[str, str]:
    """`LaunchSpec.secret_env` for the key: child variable -> the FILE-resolved VALUE. Only a
    key read from its key file is snapshotted here, because it has no live source name to
    read at launch; an env-sourced key is read live by `launch_env`, never snapshotted stale
    (a revoked or rotated variable then refuses the launch or reads its live value)."""
    if not ep.api_key_env:
        return {}
    got = got if got is not None else resolve_key(ep)
    if got.source == "file":
        return dict.fromkeys(names or (ep.api_key_env,), got.value)
    return {}


def resolve_key(ep: Endpoint) -> review_keys.KeyResult:
    """The lane's key at launch: its variable first, then its key file (the same resolver the
    reviewers use). The value goes to the child's environment only, never into the rendered
    provider block, which names the variable alone."""
    return review_keys.resolve_key(ep.api_key_env, ep.api_key_file)


def model_arg(ep: Endpoint) -> str:
    """The ``provider/model`` string for ``--model``."""
    return f"{ep.provider}/{ep.model}"


def probe_plan(ep: Endpoint, harness: str) -> Result:
    """The live probe, as the one thing not done offline. Always `unavailable` here: it calls the
    endpoint and uses a key, which needs the operator's consent."""
    return unavailable(
        f"live tool-call probe for {ep.route!r}/{ep.model} with {harness}: ask the operator; "
        "run `<harness> run --model "
        f"{model_arg(ep)} 'call the tool'` in a scratch dir, then record tool_call verified"
    )


@dataclass(frozen=True)
class Prepared:
    """What a launcher needs of an endpoint: pass ``home`` as `LaunchSpec.home`, ``env`` as
    `LaunchSpec.env` (child variable -> SOURCE NAME), ``secret_env`` as
    `LaunchSpec.secret_env` (a child variable -> resolved key VALUE) and ``model`` to the
    harness's model flag."""

    endpoint: Endpoint
    home: Path
    config: Path
    env: dict[str, str]  #: the key env var -> SOURCE NAME (the value is read live at launch)
    secret_env: dict[str, str] = field(
        repr=False
    )  #: the key env var -> resolved key VALUE (a secret)
    model: str
    probe: Result  #: the live tool-call probe: `unavailable` until the operator runs it


def prepare(
    cat: modelreg.Catalog,
    route: str,
    harness: str,
    home: Path,
    model: str = "",
    *,
    require_tools: bool = True,
    allow_unverified_harness: bool = False,
) -> Prepared | Result:
    """Resolve the route and write its private provider block under ``home`` in one call.
    A harness whose custom-provider support is not verified or documented (opencode, until it
    is installed and read) is refused unless ``allow_unverified_harness``."""
    bad = data_problems()
    if bad:
        return unavailable(f"harness provider data is malformed: {bad[0]}")
    lay = layout(harness) or {}
    support = lay.get("custom_provider") or {}
    if support.get("s") in facts.READABLE and support.get("v") is not True:
        return unavailable(f"{harness!r}: recorded as NOT accepting a custom provider block")
    if support.get("s") not in facts.READABLE and not allow_unverified_harness:
        return unavailable(
            f"{harness!r}: custom OpenAI-compatible provider support is "
            f"{support.get('s', 'not recorded')}; read it with the installed {harness} first"
        )
    ep = resolve(cat, route, model, require_tools=require_tools)
    if isinstance(ep, Result):
        return ep
    got = resolve_key(ep) if ep.api_key_env else None
    if ep.api_key_env and not got:
        return unavailable(got.reason or f"no API key: set ${ep.api_key_env} in the environment")
    cfg = write_private(ep, harness, home)
    if isinstance(cfg, Result):
        return cfg
    return Prepared(
        ep,
        home,
        cfg,
        launch_env(ep, got),
        secret_env(ep, got),
        model_arg(ep),
        probe_plan(ep, harness),
    )
