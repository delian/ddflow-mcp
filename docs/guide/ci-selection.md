# What a selected ci run takes

[Back to the front door](../../README.md)

A selected run (`ddflow ci run`, the unit_tests gate, `ddflow tests --item`) takes the tests
a change reaches instead of the whole suite. It picks a test when it is a changed test, imports a
changed module (one or two hops, never through a hub), is named after a changed file, declares
`GOVERNS` for a changed path, spells a changed identifier or lists a changed package, and, since
`[gates].unit_tests_reads_index = "on"` (default), when it **reads** a changed path.

## Tests that read a file

A test opens a doc, a template, a golden snapshot or the README by its path, never by an import,
so a change to one selected no test, and two red mains came through that: a driver doc edited
without its packaged copy, and README rows past the line budget. The reads index lists, for
every test source and without running anything, the repository paths it reads:

* a path expression over the ast: `ROOT / "docs" / "x.md"`, `Path("a/b")`, `.joinpath`,
  `os.path.join`, `open(...)`, `.glob` and `.rglob`; `ROOT` and any other name is followed to its
  assignment (`Path(__file__).resolve().parents[1]` is the repository root); a parametrized
  argument or a loop over literals reads each value; a run-time tail (`f"{kind}.toml"`) reads the
  directory it is joined to;
* a string literal that holds a `/` and is spelt as a path;
* the golden snapshot a test owns: `tests/**/__snapshots__/test_x.ambr` for `test_x.py`.

A change selects the tests whose read is that exact path, a directory above it, or a pattern
that matches it, each with the reason `reads <path>`. Left out on purpose: a bare top directory a
scanner walks (`ddflow`, `tests`, `ddflow/**/*.py`), which belongs to the always-run guards, and a
path built entirely at run time. A path read by more tests than `[gates].unit_tests_max_files`
keeps the ones that name it most exactly and the rest are reported as cut, never dropped silently.

The index is cached by the digest of each test's source in `.ddflow/local/cache/test-reads.json`
(a warm build parses nothing; a cold one is a few seconds on this repository).

Switch it off for the project with `ddflow config gates.unit_tests_reads_index off`, for this
machine with `--local`, per run with `DDFLOW_GATES_UNIT_TESTS_READS_INDEX`, or over MCP with
`ddflow_configure`. Prompt example: "do not select tests by the files they read" is that command.
