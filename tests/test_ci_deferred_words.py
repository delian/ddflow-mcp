"""B-ci-deferred-docstring-says-when-due: the listing starts nothing, and its handler says so."""

from ddflow.surfaces.commands import ci


def test_the_handler_says_that_only_run_starts_the_suite():
    said = " ".join((ci._cmd_deferred.__doc__ or "").split())
    assert "only --run starts" in said and "or when one is due" not in said, said
