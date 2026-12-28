"""`ddflow help`: the topics, and one page as text. Apart from `api.setup`, whose module it was in,
because the parser names the topics and `ddflow help` runs without the rest of the api (B31990d1aa8)."""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..services import help as H
from ..services.prompts import TemplateError


def topics() -> list[str]:
    """The names `ddflow help <topic>` takes."""
    return list(H.TOPICS)


def help_topic(
    repo: Path, *, topic: str = "", tools: dict | None = None, agent: str = ""
) -> O.Outcome:
    """What this is, what it can do, and what the workflow is.

    `tools` is handed IN by the surface: `services/` sits below `surfaces/`, so the help
    renderer may not reach up for the tool registry, and the generated capability inventory
    must come from the LIVE table rather than a hand-kept second copy.
    """

    try:
        text = H.render_topic(topic, repo) if topic else H.render_index(repo, tools=tools or {})
    except TemplateError as exc:
        return O.failed("help", str(exc), topic=topic or "index", text="", topics=topics())
    return O.ok("help", topic=topic or "index", text=text, topics=topics())
