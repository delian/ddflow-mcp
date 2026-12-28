"""Root conftest: loads the plugin that keeps the suite off the real repository.

``tests/_isolation.py`` must run before any test module (and in every xdist worker), and a
``pytest_plugins`` declaration is only allowed in a root conftest.

A pytest run NESTED in a fixture below ``<root>/.ddflow/`` (the project's temp folder, where
pytest's own ``tmp_path`` lives: TMP-root) finds this file through its ancestors: it is not the
suite of this repository, so the plugin that watches the real repository is not loaded for it.

``tests/_suite_order.py`` starts the longest tests of a full run first; ``tests/_collect_selected.py``
reads a folder once, however many of its files a run names.
"""

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / "tests"))

_NESTED = (_HERE / ".ddflow") in (Path.cwd().resolve(), *Path.cwd().resolve().parents)

pytest_plugins = [] if _NESTED else ["_isolation", "_suite_order", "_collect_selected"]
