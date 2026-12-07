"""The doctor note for a generated view that fell behind the event log.

A view's first line says where in the log its BODY was rendered (`LogStamp`); this judges
whether the body is still what the log renders and, when not, how long ago that was."""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from ...core import clock
from .head import split_view, view_difference

_VIEW_DIR = "docs/ddflow"


def stale_views(
    repo: Path, cfg: Config, views: dict[str, str] | None, now: float | None = None
) -> list[str]:
    """NOTES for each generated view whose body no longer matches what the log renders and
    that was rendered more than `[docs].view_stale_s` ago (or carries no render stamp at all).

    The stamp (`as-of`, `log-head`, `events` in the first line) says where in the log the
    BODY was rendered; a view whose body is still right is never stale, however old its
    stamp. Hand-edited and newer-format views are other checks' business."""
    limit = cfg.docs.view_stale_s
    if limit <= 0 or not views:
        return []
    when = clock.now_utc().timestamp() if now is None else now
    out: list[str] = []
    for name, want in sorted(views.items()):
        path = Path(repo) / _VIEW_DIR / name
        try:
            have = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        head, _body = split_view(have)
        if head is None or view_difference(have, want) != "stale":
            continue
        if head.log is None:
            age = "was rendered before render stamps existed"
        else:
            try:
                secs = when - clock.parse_ts(head.log.as_of).timestamp()
            except ValueError:
                secs = None
            if secs is None:
                age = f"carries a render stamp that cannot be read (as-of={head.log.as_of!r})"
            elif secs <= limit:
                continue
            else:
                age = (
                    f"was rendered as of {head.log.as_of} (log head {head.log.head}, "
                    f"{head.log.events} events), {clock.fmt_age(secs, 'days')} ago"
                )
        out.append(
            f"{_VIEW_DIR}/{name} is stale: it {age} and the event log has moved on. "
            f"Regenerate it: `ddflow render` (then commit it)."
        )
    return out
