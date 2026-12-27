"""The operator's consent to write shared files (`services.file_consent`), for tests in which an
agent installs ddflow into a project: what `ddflow config --set` leaves after an approval."""

from pathlib import Path

from ddflow.infra import tomlcfg as TC
from ddflow.services import file_consent as FC


def grant(tree: Path, *kinds: str) -> None:
    """Record consent for ``kinds`` (default: every shared file) in the checkout ``tree``."""
    names = kinds or tuple(FC.kind(r) for r in FC.shared_files())
    path = tree / ".ddflow" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    text = path.read_text("utf-8") if path.exists() else ""
    literal = FC.consents_literal(dict.fromkeys(names, True))
    path.write_text(TC.upsert(text, FC.KEY, literal), "utf-8")
