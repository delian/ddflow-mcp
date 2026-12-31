"""Probe locations that cite a Python file and test (bug B571e586f0a)."""

from ddflow.api.review.triage_probe import _probe_mentions_location

LOCATION = "tests/test_digest_cli.py test_asking_writes_nothing"


def test_probe_naming_the_findings_file_and_test_matches_its_location():
    probe = (
        "tests/test_digest_cli.py fixed in eaf6bdf141: "
        "tests/test_digest_cli.py::test_asking_writes_nothing asserts exit 0"
    )

    assert _probe_mentions_location(probe, {"location": LOCATION})


def test_probe_naming_another_test_file_does_not_match_the_location():
    probe = "tests/test_other.py::test_asking_writes_nothing passed"

    assert not _probe_mentions_location(probe, {"location": LOCATION})


def test_other_whitespace_in_a_location_keeps_its_previous_behavior():
    probe = "dir with space/foo.py::test_name passed"

    assert not _probe_mentions_location(probe, {"location": "dir with space/foo.py test_name"})
