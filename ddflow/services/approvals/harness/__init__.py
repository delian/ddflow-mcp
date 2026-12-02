"""The harness channel (L2): a person answers an AskUserQuestion in the agent's own chat.

This package is the former ``ddflow/services/approvals/harness.py`` split by storage and
attestation concern (r-small-files): ``_cache`` owns content generations and listing reuse,
``_transcript`` reads JSONL transcripts, ``_session``
resolves descriptor-owned SQLite stores, and ``_core`` owns payloads, proof verification and
attestation. The old import path and every helper it exposed remain available through lazy
name re-exports; the sibling modules are real attributes for targeted monkeypatches.
Importing ``_core`` retains the old module's level-verifier registration side effect.
"""

from __future__ import annotations

from ddflow.core import _reexport

from . import _cache as _cache
from . import _core as _core
from . import _session as _session
from . import _transcript as _transcript

#: Public (and patch-covered private) name -> the submodule that defines it.
_SUBMODULE_OF = {
    # payload, proof and attestation
    "E": "_core",
    "harnessreg": "_core",
    "WAITING": "_core",
    "VIA": "_core",
    "LEVEL": "_core",
    "TYPED_PROOF": "_core",
    "GRADE_T3_CHAT": "_core",
    "KNOB_T3": "_core",
    "WINDOW_CHOICE_HOURS": "_core",
    "WINDOW_CHOICE_POLICY": "_core",
    "_forbidden": "_core",
    "chat_t3": "_core",
    "typed_t3": "_core",
    "labels": "_core",
    "window_label": "_core",
    "_canon_of": "_core",
    "_generic": "_core",
    "_outcome": "_core",
    "_surfaced_question": "_core",
    "_authorized_window": "_core",
    "payload": "_core",
    "find_all": "_core",
    "find": "_core",
    "_declares_native_operation": "_core",
    "_native_proof_owners": "_core",
    "_proves": "_core",
    "verify": "_core",
    "t3_refusal": "_core",
    "attest": "_core",
    "attest_pending": "_core",
    # JSONL transcripts and native operations
    "TOOL": "_transcript",
    "CODEX_WORK_QUESTION": "_transcript",
    "CODEX_REPLY_START": "_transcript",
    "CODEX_REPLY_END": "_transcript",
    "CODEX_QUESTION_KEY_FIELDS": "_transcript",
    "TYPED": "_transcript",
    "Attested": "_transcript",
    "_resolved": "_transcript",
    "_dirs": "_transcript",
    "_transcript_roots": "_transcript",
    "_native_tools": "_transcript",
    "_files": "_transcript",
    "_mtime": "_transcript",
    "_listing_cache": "_cache",
    "_batch_get": "_cache",
    "_is_sqlite": "_transcript",
    "_text": "_transcript",
    "_stat_key": "_cache",
    "_content_key": "_cache",
    "_content_source": "_cache",
    "_lines": "_cache",
    "_lines_cached": "_cache",
    "_answers_of": "_transcript",
    "_note_uses": "_transcript",
    "_note_results": "_transcript",
    "_answers_cached": "_transcript",
    "_json_field": "_transcript",
    "_codex_replies": "_transcript",
    "_codex_answer": "_transcript",
    "_note_codex": "_transcript",
    "scan": "_transcript",
    "_human_text": "_transcript",
    "_typed_of": "_transcript",
    "_typed_cached": "_transcript",
    "scan_typed": "_transcript",
    # descriptor-owned SQLite stores
    "read_only_rows": "_session",
    "KILO_DB": "_session",
    "KILO_TOOL": "_session",
    "scan_kilo": "_session",
    "_kilo_dbs": "_session",
    "_kilo_answer": "_session",
    "_kilo_question_parts": "_session",
    "_kilo_question_parts_cached": "_session",
    "_SessionStore": "_session",
    "_fallback_stores": "_session",
    "_store_candidates": "_session",
    "_session_stores": "_session",
    "_session_answer": "_session",
    "_question_parts": "_session",
    "_question_parts_cached": "_session",
    "scan_session_store": "_session",
}

_reexport.reexport(globals(), _SUBMODULE_OF, __name__)
del _reexport
