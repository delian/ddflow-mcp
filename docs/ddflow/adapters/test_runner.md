# Adapter family `test_runner`

Port: **TestRunner**, declared in `ddflow/adapters/test_runner.py` and marked `@port`.

How ddflow reads and narrows the project's own test command (the configured ci / unit_tests
command stays the source of truth). Every method is pure text in, text out: recognise a command,
narrow it to test ids, say whether it stops at its first failure and lift that, list ids, read the
failing tests and the counts out of its output. A thing a runner cannot do reads as "" / None /
False, and the proof, the member bisect and the scheduled whole-suite run record partial or
unavailable, never a pass.

- **Adapters** (`ddflow/services/testrunner/`): `PytestRunner` (the pytest launcher, option and
  node-id reading that used to sit in `testselect` and `red_proof`) and `DeclaredRunner`, a runner
  described by a `Spec` of data. The built-in kinds `go`, `cargo` (also nextest), `jest` (also
  vitest) and `ctest` are presets of that `Spec`; `junit` and `custom` are declared in
  `[test_runner]` (`match`, `narrow_command`, `collect_command`, `unlimited_failures`,
  `stops_by_default`, `stop_pattern`, `result_format`, `failure_regex`, `pass_regex`,
  `failed_exit`, `ignore_pattern`). `resolve(command, cfg)` picks the runner; `kind = auto`
  takes the first built-in that recognises the command.
- **Fake:** `FakeTestRunner` in `ddflow/adapters/fakes/test_runner.py`.
- **Conformance cases:** tests/test_adapter_test_runner.py; end to end over a shell script that
  prints JUnit XML, no Python runner, in tests/test_test_runner_stacks.py.
- **Ratchet:** `red_proof`, `member_probe` and the gate execution path name no pytest word; the
  Python import-graph selector keeps its count from growing until a TestSelector port exists
  (tests/test_test_runner_stacks.py).

Not yet behind the port: test SELECTION for non-Python stacks (a `covers` map). A change in a Go,
Rust or JavaScript tree selects no test, so the proof runs the whole suite through the runner.

Known limits (open, owned by bug B-test-runner-known-limits-2 and its fix task fix-B-test-runner-known-limits-2): Go ids drop the package, so
same-named tests in two packages collide; `unlimited_failures` has no environment form, so a
fail-fast set by environment is invisible to `stops_early`; `stops_by_default` cannot turn a
preset's True off (use `kind = "custom"`); declared runners have no `not_found`, `needs_listing`
or `locate` beyond the `collect_command` listing; pytest commands are rebuilt with shlex, which can
alter exotic shell syntax; pytest's value-taking options are an enumeration; `id_separator` has no
way to say "unset" apart from its default; a jest test named `Console` whose failure message is
exactly a bare `console.<call>` line is read as the console header.

The pattern is in [README.md](README.md).
