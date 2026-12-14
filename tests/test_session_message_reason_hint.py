"""B5278c75c3c: wake reason and message text must not be conflated on the CLI."""

from conftest import run_cli

from ddflow.services import inbox as IB
from ddflow.surfaces.declared.records.sessions import COMMANDS

HINT = "free text goes in --text"


def test_b5278c75c3c_session_reason_help_points_message_text_to_text(repo):
    """The wake-kind option documents that message prose belongs to --text."""

    run_cli(repo, "init")

    code, out, err = run_cli(repo, "session", "message", "--help")

    assert code == 0, err
    assert HINT in out


def test_b5278c75c3c_session_reason_invalid_choice_points_to_text(repo):
    """An invalid wake kind gives the recipient option in the argparse refusal."""

    run_cli(repo, "init")

    code, _out, err = run_cli(
        repo,
        "session",
        "message",
        "--to",
        "other-lane",
        "--text",
        "hi",
        "--reason",
        "need a review",
    )

    assert code != 0
    assert "invalid choice" in err
    assert "(choose from 'message', 'ready', 'merge_offer', 'yield', 'approval')" in err
    assert HINT in err


def test_b5278c75c3c_mcp_reason_description_stays_surface_neutral():
    """The MCP property description must not point at a CLI-only --flag."""

    command = next(c for c in COMMANDS if c.path == ("session", "message"))
    reason = next(p for p in command.params if p.name == "reason")

    assert "--text" not in reason.help


def test_b69949df6ea_reason_help_choices_and_runtime_share_one_enumeration():
    command = next(c for c in COMMANDS if c.path == ("session", "message"))
    reason = next(p for p in command.params if p.name == "reason")

    assert IB.REASONS == ("message", "ready", "merge_offer", "yield", "approval")
    assert tuple(reason.choices) == IB.REASONS
    assert all(kind in reason.help for kind in IB.REASONS)
    assert "free text" in reason.help.lower()
