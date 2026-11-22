"""Every typed tool has a wire-shape row, in EVERY selected ci (B733a792c10).

`test_every_typed_tool_has_a_wire_shape_row` lives in tests/test_api_layer_wire.py, a 95-case
file a selected run reaches only through its imports: a lane that added a tool (RS-durable-work-dir:
`ddflow_work_path`) without the row passed its selected ci and turned main red. This file re-exports
the one cheap check and declares `ALWAYS = True`, so every selected ci runs it and the lane sees
red before merging. The parametrised parity cases stay in their own file.
"""

from __future__ import annotations

from test_api_layer_wire import test_every_typed_tool_has_a_wire_shape_row  # noqa: F401

ALWAYS = True  # a new tool reaches no import of this check: always run (B733a792c10)
