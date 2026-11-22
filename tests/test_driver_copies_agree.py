"""The two copies of the implement-phase driver must agree (B3acfabb8d4).

`docs/ddflow/drivers/implement-phase.md` (this repo's own copy, inside a managed region) and
`ddflow/templates/drivers/implement-phase.md` (the packaged copy `adopt` installs) carry one
text. A change to ONE of them is reached by no import closure -- both are Markdown the tests read
from disk -- so a selected `ddflow ci run` never held the tests that compare them, and main went
red when a paragraph landed in one copy only. This file declares `ALWAYS = True`, so every
selected ci run takes it, and it re-exports the two existing tests that assert the agreement so
the same two run on every item.
"""

from __future__ import annotations

from test_tier_hint import test_driver_and_readme_say_advisory  # noqa: F401
from test_verify_docs import (  # noqa: F401
    test_the_driver_notes_mention_verify_and_both_copies_agree,
)

ALWAYS = True  # a change to either driver copy reaches no import: always run (B3acfabb8d4)
