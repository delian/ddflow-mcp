"""Personal-data and payment-data scan (PD-commit-scan): detectors as data, checksums, masks.

Every value that looks like personal data is built from pieces or computed here, never written
whole, so a scanner reading this file sees no contiguous card number or identifier (lesson
L59fcab8ff8). The card numbers are the networks' published test numbers.
"""

from __future__ import annotations

import pytest

from ddflow.core import pii_detect as P
from ddflow.services import pii_scan as S


def _luhn_complete(body: str) -> str:
    """``body`` plus the digit that makes it Luhn-valid."""
    return next(body + str(d) for d in range(10) if P.luhn(body + str(d)))


VISA_TEST = "4111" + "1111" * 3  # the published Visa test number
CARD_SPACED = " ".join([VISA_TEST[i : i + 4] for i in range(0, 16, 4)])
LUHN_BAD = VISA_TEST[:-1] + "2"
NO_ISSUER = _luhn_complete("9" + "0" * 14)  # Luhn-valid, but no card network issues 9...
IBAN_GOOD = "GB82" + "WEST" + "1234" + "5698" + "7654" + "32"  # the classic example IBAN
IBAN_BAD = "GB83" + IBAN_GOOD[4:]


def _egn(body: str) -> str:
    weights = (2, 4, 8, 5, 10, 9, 7, 3, 6)
    return body + str(sum(int(c) * w for c, w in zip(body, weights, strict=True)) % 11 % 10)


def _insee(body13: str) -> str:
    return body13 + f"{97 - int(body13) % 97:02d}"


# --- validators -------------------------------------------------------------------------


def test_card_needs_luhn_and_an_issuer():
    assert P.card(VISA_TEST) and P.card(CARD_SPACED)
    assert not P.card(LUHN_BAD)
    assert P.luhn(NO_ISSUER) and not P.card(NO_ISSUER)


def test_iban_needs_mod97():
    assert P.iban(IBAN_GOOD) and P.iban(" ".join([IBAN_GOOD[i : i + 4] for i in range(0, 22, 4)]))
    assert not P.iban(IBAN_BAD)


def test_us_ssn_excludes_never_issued_ranges():
    assert P.us_ssn("123-45-" + "6789")
    for bad in ("000-12-3456", "666-12-3456", "900-12-3456", "123-00-4567", "123-45-0000"):
        assert not P.us_ssn(bad), bad


def test_bg_egn_needs_a_real_date_and_its_check_digit():
    good = _egn("750101" + "123")
    assert P.bg_egn(good)
    assert not P.bg_egn(good[:-1] + str((int(good[-1]) + 1) % 10))
    assert not P.bg_egn(_egn("751301" + "123"))  # month 13 is no month in any century


def test_the_eu_starter_set_checks_its_checksums():
    assert P.es_dni_nie("12345678" + "Z") and not P.es_dni_nie("12345678" + "A")
    nie_number = "01234567"
    assert P.es_dni_nie("X" + nie_number[1:] + P._DNI_LETTERS[int(nie_number) % 23])
    assert P.nl_bsn("111" + "222" + "333") and not P.nl_bsn("111" + "222" + "334")
    insee = _insee("1" + "84" + "12" + "76" + "451" + "089")
    assert P.fr_insee(insee) and not P.fr_insee(insee[:-2] + "00")
    assert P.it_codice_fiscale("RSSMRA" + "85T10A562" + "S")
    assert not P.it_codice_fiscale("RSSMRA" + "85T10A562" + "T")
    assert P.de_tax_id("8609574" + "2719") and not P.de_tax_id("8609574" + "2710")


def test_contact_validators_skip_reserved_and_fictional_values():
    assert P.email("someone@" + "company" + ".io")
    for reserved in ("a@example.com", "a@mail.example.org", "a@host.test", "a@x.invalid"):
        assert not P.email(reserved), reserved
    assert P.phone("+359 88 " + "123 4567")
    assert not P.phone("+1 202 " + "5550123")  # 555-01xx: reserved for fiction


# --- rules as data --------------------------------------------------------------------------


def test_the_shipped_rules_parse_with_every_group_on():
    rules = S.load()
    groups = {d.group for d in rules.active()}
    assert groups == set(P.GROUPS)
    actions = {d.id: d.action for d in rules.active()}
    assert actions["email"] == actions["phone"] == "warn"
    assert all(a == "block" for k, a in actions.items() if k not in ("email", "phone"))


def test_a_project_layer_may_tighten_but_never_loosen():
    shipped = S.PACKAGED.read_text(encoding="utf-8")
    raised = '[[detector]]\nid = "email"\ngroup = "contact"\npattern = ' + (
        "'\\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}\\b'\n"
        'validator = "email"\naction = "block"\n'
    )
    assert P.parse(shipped, raised).detectors["email"].action == "block"
    off = '[[detector]]\nid = "card"\ngroup = "card"\npattern = ' + (
        "'\\b(?:\\d[ -]?){11,18}\\d\\b'\nvalidator = \"card\"\nenabled = false\n"
    )
    with pytest.raises(P.PiiRulesError, match="only tighten"):
        P.parse(shipped, off)


def test_an_allow_entry_needs_one_target_a_reason_and_a_date():
    with pytest.raises(P.PiiRulesError, match="reason and a since date"):
        P.parse('[[allow]]\npath = "tests/**"\n')
    with pytest.raises(P.PiiRulesError, match="exactly one"):
        P.parse('[[allow]]\npath = "a"\ndigest = "b"\nreason = "r"\nsince = "2026-11-27"\n')


# --- scanning -------------------------------------------------------------------------------


def _scan(*lines: str, rules=None):
    return P.scan([("f.py", i, t) for i, t in enumerate(lines, 1)], rules or S.load())


def test_a_luhn_valid_card_blocks_and_the_finding_shows_only_the_mask():
    found = _scan("pay = '" + CARD_SPACED + "'")
    assert [(f.detector, f.action) for f in found] == [("card", "block")]
    assert P.blocking(found)
    assert found[0].masked == "41…11"
    assert VISA_TEST not in repr(found[0]) and CARD_SPACED not in repr(found[0])


def test_a_luhn_invalid_number_passes():
    assert _scan("n = " + LUHN_BAD) == []


def test_an_iban_blocks_only_with_a_good_check():
    assert [f.detector for f in _scan("to: " + IBAN_GOOD)] == ["iban"]
    assert _scan("to: " + IBAN_BAD) == []


def test_a_bare_ten_digit_number_is_no_egn_without_its_keyword():
    egn = _egn("750101" + "123")
    assert _scan("ts = " + egn) == []
    assert [f.detector for f in _scan("EGN: " + egn)] == ["bg-egn"]


def test_an_allowlisted_digest_passes_with_its_reason():
    dig = P.digest(VISA_TEST)
    allow = f'[[allow]]\ndigest = "{dig}"\nreason = "published test card"\nsince = "2026-11-27"\n'
    rules = P.parse(S.PACKAGED.read_text(encoding="utf-8"), allow)
    found = _scan("x = " + VISA_TEST, rules=rules)
    assert found[0].allowed.startswith("published test card")
    assert P.blocking(found) == []


def test_emails_warn_and_never_block():
    found = _scan("contact: someone@" + "company" + ".io")
    assert [(f.detector, f.action) for f in found] == [("email", "warn")]
    assert P.blocking(found) == []


def test_only_added_lines_of_a_diff_are_scanned():
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n"
        f" keep\n-old = '{VISA_TEST}'\n+new = 1\n"
    )
    assert list(P.added_lines(diff)) == [("x.py", 2, "new = 1")]


def test_the_scan_is_deterministic():
    lines = ["a " + IBAN_GOOD, "b " + VISA_TEST, "c someone@" + "company" + ".io"]
    assert _scan(*lines) == _scan(*lines)


# --- the command: `ddflow scan` and the ddflow_view action ----------------------------------

import json  # noqa: E402
import subprocess  # noqa: E402

from conftest import run_cli  # noqa: E402


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _staged(repo, name, text):
    run_cli(repo, "init")
    (repo / name).write_text(text)
    _git(repo, "add", name)


def test_scan_staged_blocks_a_card_and_prints_no_digits_beyond_the_mask(repo):
    _staged(repo, "pay.py", "PAY = '" + CARD_SPACED + "'\n")
    code, out, err = run_cli(repo, "scan", "--staged")
    assert code == 1, out + err
    assert "pay.py:1" in out and "card" in out and "41…11" in out
    assert VISA_TEST not in out + err and CARD_SPACED not in out + err


def test_scan_staged_with_only_a_bad_checksum_is_clean(repo):
    _staged(repo, "n.py", "N = " + LUHN_BAD + "\n")
    code, out, err = run_cli(repo, "scan", "--staged")
    assert code == 0, out + err
    assert "clean" in out


def test_a_warning_alone_does_not_fail_the_scan(repo):
    _staged(repo, "c.py", "OWNER = 'someone@" + "company" + ".io'\n")
    code, out, _err = run_cli(repo, "scan", "--staged")
    assert code == 0 and "warn" in out


def test_scan_of_named_files_and_its_json_carry_no_value(repo):
    run_cli(repo, "init")
    (repo / "data.txt").write_text("iban " + IBAN_GOOD + "\n")
    code, out, _err = run_cli(repo, "--json", "scan", "data.txt")
    body = json.loads(out)
    assert code == 1 and body["status"] == "blocked"
    assert body["findings"][0]["detector"] == "iban" and IBAN_GOOD not in out


def test_a_range_git_cannot_read_is_unavailable_never_clean(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "scan", "--range", "no-such-ref..HEAD")
    assert code == 2, out + err
    assert "UNAVAILABLE" in out + err


def test_a_blocked_scan_leaves_no_value_in_the_event_log(repo):
    _staged(repo, "pay.py", "PAY = '" + VISA_TEST + "'\n")
    assert run_cli(repo, "scan", "--staged")[0] == 1
    logged = "".join(p.read_text() for p in (repo / ".ddflow" / "events").glob("*.jsonl"))
    assert VISA_TEST not in logged


@pytest.mark.parametrize(
    ("rows", "more"), [("", "... and 5 more"), ("52", "... and 3 more"), ("0", "")]
)
def test_the_report_is_bounded_by_the_output_row_cap(repo, monkeypatch, rows, more):
    run_cli(repo, "init")
    if rows:
        monkeypatch.setenv("DDFLOW_OUTPUT_MAX_ROWS", rows)
    (repo / "many.txt").write_text("".join(f"card {VISA_TEST}\n" for _ in range(55)))
    code, out, _err = run_cli(repo, "scan", "many.txt")
    assert code == 1 and (more in out if more else " more" not in out)
    assert out.count("41…11") == 55 - int(more.split()[2] if more else 0)


def test_the_view_family_scans_the_staged_change(repo):
    from helpers import rpc_call, tool_json

    from ddflow.surfaces.mcp import Server

    _staged(repo, "pay.py", "PAY = '" + VISA_TEST + "'\n")
    body = tool_json(rpc_call(Server(repo), "ddflow_view", action="scan"))
    assert body["status"] == "blocked" and body["findings"][0]["masked"] == "41…11"
    assert VISA_TEST not in json.dumps(body)


def test_an_added_line_that_starts_with_plus_plus_is_still_scanned():
    """roborev 5559 #1: inside a hunk a '+++' row is content (a line starting with '++')."""
    diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,0 +1 @@\n+++" + CARD_SPACED + "\n"
    assert [(p, n) for p, n, _t in P.added_lines(diff)] == [("x", 1)]


def test_an_unreadable_project_rules_file_is_unavailable(repo):
    """roborev 5559 #2: rules that cannot be read are a scan that could not run (exit 2)."""
    run_cli(repo, "init")
    (repo / ".ddflow" / "pii_rules.toml").write_bytes(b"\xff\xfe not utf-8")
    code, out, err = run_cli(repo, "scan", "--staged")
    assert code == 2 and "UNAVAILABLE" in out + err, (code, out, err)


def test_two_doubled_digits_are_no_german_tax_id():
    """roborev 5559 #3: exactly one digit repeats in the first ten, not two."""
    body = "1122345678"
    for check in "0123456789":
        assert not P.de_tax_id(body + check)


def test_a_layer_may_not_move_a_detector_to_another_group():
    shipped = S.PACKAGED.read_text(encoding="utf-8")
    moved = '[[detector]]\nid = "iban"\ngroup = "contact"\npattern = ' + (
        "'\\b[A-Z]{2}\\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\\b'\nvalidator = \"iban\"\n"
    )
    with pytest.raises(P.PiiRulesError, match="group"):
        P.parse(shipped, moved)


def test_a_detector_needs_a_pattern_that_matches_something():
    for pattern in ("", "x?"):
        bad = f'[[detector]]\nid = "mine"\ngroup = "contact"\npattern = "{pattern}"\n'
        with pytest.raises(P.PiiRulesError, match="pattern"):
            P.parse(bad)


def test_an_allow_that_is_not_a_list_of_tables_is_a_rules_error():
    for bad in ('[allow]\npath = "x"\n', 'allow = ["tests/*"]\n'):
        with pytest.raises(P.PiiRulesError):
            P.parse(bad)


def test_an_iban_followed_by_a_currency_word_is_still_found():
    grouped = " ".join([IBAN_GOOD[i : i + 4] for i in range(0, 22, 4)])
    assert [f.detector for f in _scan("payment: " + grouped + " EUR")] == ["iban"]


def test_a_finding_carries_no_digest_that_would_unmask_it(repo):
    """critic on 3e600ad7f: a digest beside the mask lets a reader brute-force the hidden digits
    of a low-entropy value, so findings (text and JSON) show the mask only."""
    egn = _egn("750101" + "123")
    found = _scan("EGN: " + egn)
    assert not hasattr(found[0], "digest") and P.digest(egn) not in repr(found[0])
    run_cli(repo, "init")
    (repo / "d.txt").write_text("EGN " + egn + "\n")
    code, out, _err = run_cli(repo, "--json", "scan", "d.txt")
    assert code == 1 and P.digest(egn) not in out and "digest" not in json.loads(out)["findings"][0]


def test_a_pattern_must_be_a_string():
    with pytest.raises(P.PiiRulesError, match="pattern"):
        P.parse('[[detector]]\nid = "mine"\ngroup = "contact"\npattern = 42\n')


def test_a_range_that_looks_like_an_option_is_refused(repo):
    """roborev 5565 #1: `--range=--output=FILE` must not reach git as an option."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "scan", "--range=--output=x..y")
    assert code == 3, (code, out, err)
    assert not (repo / "x..y").exists()


def test_a_twelve_digit_maestro_number_is_found():
    """roborev 5565 #2: Maestro issues 12-digit cards; the pattern must reach them."""
    maestro = _luhn_complete("50" + "0000000" + "00")  # 12 digits, issuer range 50
    assert len(maestro) == 12 and P.card(maestro)
    assert [f.detector for f in _scan("m = " + maestro)] == ["card"]


def _iban_of(country: str, bban: str) -> str:
    """A valid IBAN for ``country`` and ``bban`` (its check digits computed)."""
    moved = bban + country + "00"
    check = 98 - int("".join(str(int(c, 36)) for c in moved)) % 97
    return f"{country}{check:02d}{bban}"


def test_an_iban_whose_bban_is_whole_groups_is_found_before_a_word():
    """deepseek on ca28dd082: a BE IBAN (12-char BBAN) then ' EUR' was swallowed and failed."""
    be = _iban_of("BE", "5390" + "0754" + "7034")
    grouped = " ".join([be[i : i + 4] for i in range(0, len(be), 4)])
    assert [f.detector for f in _scan("pay " + grouped + " EUR")] == ["iban"]


def test_a_short_value_is_no_iban():
    """Rejected by length alone: mod 97 holds, the country has no length entry, 12 < 15."""
    short = _iban_of("XA", "5390" + "0754")
    moved = short[4:] + short[:4]
    assert int("".join(str(int(c, 36)) for c in moved)) % 97 == 1  # the checksum would pass
    assert not P.iban(short)


def test_two_ibans_on_one_line_are_both_found():
    """deepseek on 7bbfb7f72: a greedy match over two IBANs must not hide either."""
    be = _iban_of("BE", "5390" + "0754" + "7034")
    grouped_be = " ".join([be[i : i + 4] for i in range(0, len(be), 4)])
    grouped_gb = " ".join([IBAN_GOOD[i : i + 4] for i in range(0, 22, 4)])
    found = _scan("pay " + grouped_be + " " + grouped_gb)
    assert [f.detector for f in found] == ["iban", "iban"], found


def test_a_zero_width_pattern_is_refused():
    for pattern in ("\\\\b", "(?=\\\\d)"):
        bad = f'[[detector]]\nid = "mine"\ngroup = "contact"\npattern = "{pattern}"\n'
        with pytest.raises(P.PiiRulesError, match="pattern"):
            P.parse(bad)


def test_detector_and_allow_must_be_arrays_of_tables():
    """roborev 5572 #1: `detector = 1` is a rules error, never a crash past the unavailable path."""
    for bad in ("detector = 1\n", "allow = 1\n"):
        with pytest.raises(P.PiiRulesError):
            P.parse(bad)


def test_a_lookahead_needing_two_digits_is_refused():
    bad = '[[detector]]\nid = "mine"\ngroup = "contact"\npattern = "(?=\\\\d{2})"\n'
    with pytest.raises(P.PiiRulesError, match="pattern"):
        P.parse(bad)


def test_a_project_rules_file_that_cannot_be_read_is_never_treated_as_absent(repo):
    """roborev 5580: a symlink loop (or EACCES) must make the scan unavailable, not rules-less."""
    run_cli(repo, "init")
    rules = repo / ".ddflow" / "pii_rules.toml"
    rules.symlink_to(rules)  # points at itself: ELOOP on read
    code, out, err = run_cli(repo, "scan", "--staged")
    assert code == 2 and "UNAVAILABLE" in out + err, (code, out, err)


def test_a_huge_match_is_tried_on_a_bounded_number_of_prefixes():
    """deepseek on 8b9ed2d00: a pattern spanning a long line must not cost one try per token."""
    calls = []

    def check(value):
        calls.append(value)
        return False

    huge = " ".join(["ABCD"] * 100_000)
    assert P._accepted(huge, check) == ""
    assert len(calls) <= P.MAX_CANDIDATE_TOKENS + 1  # the whole match, then the prefixes


def test_a_dangling_rules_symlink_is_unavailable_not_absent(repo):
    """roborev 5589: a broken link is a project layer that cannot be read."""
    run_cli(repo, "init")
    (repo / ".ddflow" / "pii_rules.toml").symlink_to(repo / "gone.toml")
    code, out, err = run_cli(repo, "scan", "--staged")
    assert code == 2 and "UNAVAILABLE" in out + err, (code, out, err)


def test_a_detector_that_matches_empty_on_real_text_makes_the_scan_unavailable(repo):
    """roborev 5599: a lookahead no probe foresees must not pass silently: the scan says the
    detector is broken (unavailable), never clean."""
    run_cli(repo, "init")
    (repo / ".ddflow" / "pii_rules.toml").write_text(
        '[[detector]]\nid = "lookahead"\ngroup = "contact"\npattern = "(?=SECRET)"\n'
    )
    (repo / "x.txt").write_text("the SECRET is here\n")
    code, out, err = run_cli(repo, "scan", "x.txt")
    assert code == 2 and "lookahead" in out + err and "UNAVAILABLE" in out + err, (code, out, err)


def test_a_card_with_every_digit_spaced_is_still_validated_whole():
    """deepseek on 49bcf650f: 16 one-digit tokens must reach the validator as one value."""
    spaced = " ".join(VISA_TEST)
    assert P._accepted(spaced, P.card) == spaced


def test_separators_wider_than_one_character_are_still_found():
    """roborev 5608: ' - ' between card groups, tabs or double spaces in an IBAN, a long phone."""
    groups = [VISA_TEST[i : i + 4] for i in range(0, 16, 4)]
    assert [f.detector for f in _scan("card " + " - ".join(groups))] == ["card"]
    iban_groups = [IBAN_GOOD[i : i + 4] for i in range(0, 22, 4)]
    assert [f.detector for f in _scan("iban " + "  ".join(iban_groups))] == ["iban"]
    assert [f.detector for f in _scan("iban\t" + "\t".join(iban_groups))] == ["iban"]
    assert [f.detector for f in _scan("call +1 202 555 " + "010 123 456")] == ["phone"]


def test_a_number_before_a_card_does_not_hide_it():
    """deepseek on 47e670372: '12  <card>' was swallowed into one failing match."""
    assert [f.detector for f in _scan("12  " + CARD_SPACED)] == ["card"]
    assert [f.detector for f in _scan("12\t\t" + CARD_SPACED)] == ["card"]


def test_a_huge_line_costs_a_bounded_number_of_retries():
    """The next-token retry is capped per detector and line: a greedy pattern over a long line
    must not rescan the line once per token."""
    import time

    det = P.Detector(id="wide", group="contact", pattern=r"[A-Z0-9 ]{16,}", validator="iban")
    line = " ".join(["ABCD"] * 20_000)
    t0 = time.monotonic()
    assert list(P.scan_line(line, [det])) == []
    assert time.monotonic() - t0 < 10
