"""What `ddflow update` prints: the fields it changed, and what a replacing flag took away."""

from __future__ import annotations


def update_message(item: str, data: dict) -> str:
    msg = f"{item} updated: {', '.join(data['changed'])}"
    if data.get("branch"):
        msg += f"\n  now bound to {data['worktree']} on {data['branch']}"
    if "globs" in data["fields"]:
        # `--globs` REPLACES the list. Say what that took away: an agent widening its
        # claim with only the new paths otherwise drops the old ones from every
        # conflict check without a word (Bd8038b08a1).
        msg += f"\n  globs now: {', '.join(data['fields']['globs']) or '(none)'}"
        if data.get("globs_dropped"):
            msg += (
                f"\n  dropped:   {', '.join(data['globs_dropped'])}  (--globs replaces "
                f"the list; pass every glob, old and new, to keep them)"
            )
        if data.get("globs_withheld_note"):
            msg += f"\n  withheld:  {data['globs_withheld_note']}"
        elif data.get("globs_withheld"):
            msg += (
                f"\n  withheld:  {', '.join(data['globs_withheld'])}  (overlap another "
                f"agent's live lease; re-run with them AND the globs above once that "
                f"holder is done, since --globs replaces the list)"
            )
        if data.get("globs_overtook"):
            overtook = ", ".join(f"{w['holder']} ({w['item']})" for w in data["globs_overtook"])
            msg += (
                f"\n  overtook:  {overtook}  (a standing wait now waits on you for a glob "
                f"this just granted; finish and merge, or `ddflow release` it)"
            )
    if data.get("globs_expired_note"):
        msg += "\n  expired:   " + data["globs_expired_note"]
    for name in ("needs", "tags"):
        if data.get(f"{name}_dropped"):
            msg += (
                f"\n  {name} now: {', '.join(data['fields'][name]) or '(none)'}"
                f"\n  dropped:   {', '.join(data[name + '_dropped'])}  (--{name} replaces the "
                f"list; --add-{name} / --remove-{name} change it without repeating it)"
            )
    return msg
