"""The shipped fake of the `YamlIo` port: no PyYAML, no disk."""

from __future__ import annotations

import json
from typing import Any

from ..yamlio import YamlError
from . import fake


@fake
class FakeYamlIo:
    """A `YamlIo` over JSON, which is YAML: `dumps` writes a JSON document and `loads` reads
    one (flow-style YAML that is also JSON), so a caller's test can round-trip its data and
    read back what it wrote. Block-style YAML is outside the subset and raises `YamlError`,
    as a bad file does for the real one."""

    def loads(self, text: str) -> Any:
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except ValueError as exc:
            raise YamlError(f"not YAML this fake knows (JSON only): {exc}") from exc

    def dumps(self, data: Any) -> str:
        try:
            return json.dumps(data, indent=2) + "\n"
        except (TypeError, ValueError) as exc:
            raise YamlError(f"no YAML form: {exc}") from exc
