"""The session-start brief: every section, budgeted and trimmed to fit.

This package is the former ``ddflow/views/markdown/briefing.py`` (r-small-files), split into
``recovery``, ``sections`` and ``fit``. Every name the old module defined is re-exported here,
lazily, so ``from ddflow.views.markdown.briefing import brief`` binds what it bound before.
"""

from __future__ import annotations

from ddflow.core import _reexport

#: Name -> the submodule that defines it.
_SUBMODULE_OF = {
    "BRIEF_DECISION_CHARS": "sections",
    "BRIEF_OTHER_JOBS": "sections",
    "SECTION_TRIMMED": "fit",
    "_CAPPED_SHOWN": "sections",
    "_SECTION_FLOOR": "fit",
    "_SECTION_MORE": "fit",
    "_SECTION_NAMED": "fit",
    "_SECTION_SHARE": "fit",
    "_allowances": "fit",
    "_append_entry": "recovery",
    "_assemble": "fit",
    "_brief_current": "sections",
    "_brief_decisions": "sections",
    "_brief_jobs": "sections",
    "_brief_lessons": "sections",
    "_brief_memories": "sections",
    "_brief_ready": "sections",
    "_brief_recovery": "recovery",
    "_brief_skills": "sections",
    "_fit_sections": "fit",
    "_gate_facts": "recovery",
    "_last_prompt_of": "recovery",
    "_own_recovery": "recovery",
    "_record_id": "fit",
    "_resume_line": "recovery",
    "_trim_section": "fit",
    "brief": "fit",
    "cap_held": "sections",
}

_reexport.reexport(globals(), _SUBMODULE_OF, __name__)
del _reexport
