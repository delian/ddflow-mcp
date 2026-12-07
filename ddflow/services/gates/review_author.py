"""Author identities and refusal messages for reviewer independence."""

from __future__ import annotations

from ...config import Config, family_for, router_set
from ...config_sections.agent import ROUTER_HINTS, family_name_of, router_keys
from ...core.weights import has_model_name


def _author_identity(author_model: str, cfg: Config) -> tuple[list[str] | None, str]:
    """(routed, family) the AUTHOR resolves to, so `reviewer_independence` only carries
    the branches (r-small-files budget): the family SET a router model draws on (NONE
    when it is no router) and its single family, stripped and lowercased.

    Compared case-blind on BOTH sides: a map value 'Alibaba' and a declared 'ALIBABA'
    are one family (B-fam-case). A bare family name is an identity of its own:
    `[agent].family` / DDFLOW_AGENT_FAMILY says "the AUTHOR is this family" with no
    model id to record (DX-author-family), so it must not resolve to "" and read as an
    unrecognised model, and it is judged BEFORE the router map: a router key spelling
    the family would otherwise hijack that identity, and an empty entry would
    misdiagnose the family as a router. A family is EXACT and case-blind
    (`family_name_of`); the router map is consulted only when the
    author is no configured family.
    """
    bare_family = family_name_of(author_model, cfg.agent.families)
    if bare_family:
        return None, bare_family
    routed = router_set(author_model, cfg.agent.routers)
    if routed is not None:
        return routed, ""
    if router_keys(author_model, ROUTER_HINTS):
        # An old override may omit a shipped router. Only an explicit single-family
        # model entry can override it; a provider substring in the model name cannot.
        model_key = author_model.strip().lower()
        exact = {
            family.strip().lower()
            for hint, family in cfg.agent.families.items()
            if hint.strip().lower() == model_key and family.strip()
        }
        return (None, exact.pop()) if len(exact) == 1 else ([], "")
    if not has_model_name(author_model, cfg.agent.families):
        return None, ""
    return None, family_for(author_model, cfg.agent.families).strip().lower()


def _author_no_identity_refusal(
    author_model: str, routed: list[str] | None, author_fam: str, cfg: Config
) -> str:
    """The refusal when the author resolved to no identity a reviewer can stand against,
    "" for anything else. Each branch was a `reviewer_independence` early return; moved
    out so that function keeps its branch count under the architecture guard."""
    if routed == []:
        keys = router_keys(author_model, cfg.agent.routers) or router_keys(
            author_model, ROUTER_HINTS
        )
        entries = ", ".join(repr(key) for key in keys)
        return (
            f"the author's model {author_model!r} is a router in [agent].routers with "
            f"no families listed, so no reviewer can be shown to sit outside the models "
            f"it drew on. List every family your plan routes it to under "
            f"[agent.routers] ({entries})."
        )
    if not author_model.strip():
        # Quoting `''` back at the agent named nothing it could act on (B7a5c63e3d2).
        return (
            "the author's model is unknown, so no reviewer can be shown to differ from "
            "it: pass `--model <author model>` (or an `[agent].families` family name) "
            "(`model` over MCP), declare it once with `ddflow session start --model "
            "<author model>` under the same identity, or set `[agent].family` "
            "(DDFLOW_AGENT_FAMILY) so no model id is ever written to the log."
        )
    if routed is None and not author_fam:
        return (
            f"the author's model {author_model!r} is not in [agent].families, so no "
            f"reviewer can be shown to differ from it. Add it to the map (or, for a "
            f"model that routes across providers, to [agent].routers with the families "
            f"it draws on), pass `--model` with a name the map recognises, or pass a "
            f"family name value of [agent].families (`[agent].family` / "
            f"`DDFLOW_AGENT_FAMILY` does the same): the family is the author then, with "
            f"no model id recorded."
        )
    return ""
