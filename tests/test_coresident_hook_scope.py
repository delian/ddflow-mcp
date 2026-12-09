"""HYB-co-hook-scope: a user-run session is a user for continuation; a lane keeps its own latch.

Two fake sessions of one harness: one user-run (no `lane.launched` note, empty scope), one ddflow
lane (scoped to its item)."""

from __future__ import annotations

from ddflow.api.setup.hooks_continuation import user_scoped
from ddflow.config import Config
from ddflow.core import continuation as CC


def user() -> CC.Inputs:
    return CC.Inputs(mode="auto", held=("T1",), ready=("T2",))


def lane() -> CC.Inputs:
    return CC.Inputs(mode="auto", held=("T1",), ready=("T2",), scope="T1")


def test_user_run_session_follows_user_mode_lane_does_not() -> None:
    u = user_scoped(user(), "off", False)
    assert u.mode == "off" and CC.decide(u).action == CC.STOP  # no re-prompt for the user
    ln = user_scoped(lane(), "off", False)
    assert ln.mode == "auto" and CC.decide(ln).action == CC.CONTINUE  # the lane keeps its latch


def test_inherit_changes_nothing_and_the_sessions_own_mode_wins() -> None:
    assert user_scoped(user(), "inherit", False) == user()
    assert user_scoped(user(), "off", True) == user()  # the operator set this session's mode


def test_user_can_enable_ask_or_auto_per_the_knob() -> None:
    from dataclasses import replace

    project_off = replace(user(), mode="off")  # the project says off; the user enabled auto
    assert CC.decide(project_off).action == CC.STOP
    assert CC.decide(user_scoped(project_off, "auto", False)).action == CC.CONTINUE
    assert CC.decide(user_scoped(project_off, "ask", False)).action == CC.NOTE
    assert CC.decide(user_scoped(user(), "ask", False)).action == CC.NOTE


def test_the_knob_default_keeps_todays_behaviour_and_validates() -> None:
    assert Config().continuation.user_mode == "inherit"
    Config.check({"continuation": {"user_mode": "off"}}, layer="local")
    import pytest

    from ddflow.config import InvalidValue

    with pytest.raises(InvalidValue):
        Config.check({"continuation": {"user_mode": "sometimes"}}, layer="local")


def test_the_on_phrase_releases_a_user_session_from_user_mode_off(tmp_path) -> None:
    from dataclasses import replace

    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "off"
    sid = "h-ses_x"
    assert "is on (mode auto" in CS.on_prompt(tmp_path, cfg, sid, "continue on")
    session = CS.load_state(tmp_path, sid)
    assert session.pinned and session.mode == ""  # released, the mode itself still follows config
    inp = user_scoped(
        replace(user(), mode=CS.mode_for(cfg, "", session)),
        "off",
        bool(session.mode) or session.pinned,
    )
    assert CC.decide(inp).action == CC.CONTINUE
    CS.on_prompt(tmp_path, cfg, sid, "continue off")
    after = CS.load_state(tmp_path, sid)
    assert after.mode == "off" and not after.pinned


def test_a_lane_that_heard_the_on_phrase_still_follows_a_later_project_off(tmp_path) -> None:
    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "off"
    CS.on_prompt(tmp_path, cfg, "h-ses_lane", "continue on")
    cfg.continuation.mode = "off"  # the project is turned off afterwards
    session = CS.load_state(tmp_path, "h-ses_lane")
    assert session.mode == ""  # nothing pinned in the mode: the lane follows the project
    cfg.continuation.user_mode = "auto"  # a user session would now continue; a lane must not
    scoped = lane()
    scoped = type(scoped)(**{**scoped.__dict__, "mode": CS.mode_for(cfg, "", session)})
    # not released (a lane never is): the scope check alone keeps it stopped; without it, `auto` wins
    assert CC.decide(user_scoped(scoped, "auto", False)).action == CC.STOP
    assert CC.decide(user_scoped(scoped, "auto", session.pinned)).action == CC.STOP
    plain = type(scoped)(**{**scoped.__dict__, "scope": ""})
    assert CC.decide(user_scoped(plain, "auto", False)).action == CC.CONTINUE  # the user does


def test_the_on_phrase_with_inherit_follows_the_configuration_as_before(tmp_path) -> None:
    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "inherit"
    CS.on_prompt(tmp_path, cfg, "h-ses_y", "continue off")
    CS.on_prompt(tmp_path, cfg, "h-ses_y", "continue on")
    session = CS.load_state(tmp_path, "h-ses_y")
    assert session.mode == "" and not session.pinned


def test_the_on_phrase_note_does_not_claim_on_when_the_project_is_off(tmp_path) -> None:
    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "off"
    cfg.continuation.mode = "off"
    note = CS.on_prompt(tmp_path, cfg, "h-ses_z", "continue on")
    assert "stays off" in note and "is on" not in note
    cfg.continuation.user_mode = "inherit"  # the same project off, no user_mode: the plain note
    plain = CS.on_prompt(tmp_path, cfg, "h-ses_z2", "continue on")
    assert "stays off" not in plain and "follows the configuration again" in plain


def test_the_on_phrase_does_not_turn_off_a_user_session_enabled_by_user_mode_auto(tmp_path) -> None:
    from dataclasses import replace

    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "auto"
    cfg.continuation.mode = "off"
    CS.on_prompt(tmp_path, cfg, "h-ses_a", "continue on")
    session = CS.load_state(tmp_path, "h-ses_a")
    assert not session.pinned  # auto already enabled it: a release would hand it back to off
    inp = user_scoped(
        replace(user(), mode=CS.mode_for(cfg, "", session)),
        "auto",
        bool(session.mode) or session.pinned,
    )
    assert CC.decide(inp).action == CC.CONTINUE


def test_colliding_phrases_leave_the_off_switch_in_charge(tmp_path) -> None:
    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "off"
    cfg.continuation.session_on_phrase = cfg.continuation.session_off_phrase
    CS.on_prompt(tmp_path, cfg, "h-ses_c", "continue off")
    session = CS.load_state(tmp_path, "h-ses_c")
    assert session.mode == "off" and not session.pinned


def test_the_on_phrase_note_names_user_mode_when_it_still_decides(tmp_path) -> None:
    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "auto"
    cfg.continuation.mode = "off"
    note = CS.on_prompt(tmp_path, cfg, "h-ses_n", "continue on")
    assert "`user_mode` (auto)" in note


def test_a_pin_from_user_mode_off_does_not_outlive_a_move_to_auto(tmp_path) -> None:
    from dataclasses import replace

    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.user_mode = "off"
    cfg.continuation.mode = "off"
    CS.on_prompt(tmp_path, cfg, "h-ses_p", "continue on")
    session = CS.load_state(tmp_path, "h-ses_p")
    assert session.pinned
    cfg.continuation.user_mode = "auto"  # the person later enables user sessions outright
    from ddflow.api.setup import hooks_continuation as HC

    set_ = HC.released(session, cfg.continuation.user_mode)
    assert session.pinned and set_ is False  # the stale pin reaches the gate and is ignored
    inp = user_scoped(replace(user(), mode="off"), "auto", set_)
    assert CC.decide(inp).action == CC.CONTINUE  # the stale pin is ignored under auto


def test_colliding_phrases_do_not_re_arm_a_lane_latch(tmp_path) -> None:
    from dataclasses import replace

    from ddflow.services import continuation as CS

    cfg = Config()
    cfg.continuation.session_on_phrase = cfg.continuation.session_off_phrase
    CS.save_state(tmp_path, "h-ses_f", replace(CS.SessionState(), final=True))
    note = CS.on_prompt(tmp_path, cfg, "h-ses_f", "continue off")
    assert note.startswith(
        "continuation off for this session"
    )  # the off branch ran, not the on one
    assert CS.load_state(tmp_path, "h-ses_f").final  # and the latch is untouched
