# The job condition language (SJ-when-grammar)

A job's `when` is a condition over the derived facts of [job-facts.md](job-facts.md). It is a closed,
hand-written grammar (`core/jobwhen.py`, `core/jobwhen_run.py`), pure and typed. Decision
D-schedule-semantics-2026-11-23.

    facts.main_red == false
      && facts.churn_lines(since="last_run", globs=["src/**"]) >= 200
      && (facts.idle_for_minutes > 10m || facts.queue_idle)

## The language

| Piece | Forms |
|---|---|
| literals | `42`, `2.5`, `true`, `false`, `"text"` (escapes `\n \t \\ \" \'`), durations `90s 15m 2h30m 1d 1w`, timestamps `@2026-12-01T09:00:00Z` (a zone is required), lists `[1, 2, 3]` |
| facts | `facts.NAME`, or `facts.NAME(arg=literal, ...)` with the fact's own named arguments |
| comparison | `== != < <= > >=` (no chaining), `in`, `not in` |
| logic | `and` `&&`, `or` `||`, `not` `!`; `and`/`or` chains are one flat node and short-circuit |
| arithmetic | `+ - * /` and unary `-` |
| functions | `min max abs len contains startswith endswith any all days_since ratio` and no others |

Not in it: loops, recursion, assignment, user functions, attribute or item access, imports, `eval`, a ternary.
A name starting with `_` and any non-ASCII character outside a string are refused.

## Types and refusals

Types are `int float bool str duration timestamp list`. A fact's type and its arguments' types come from the
registry (`jobwhen_grammar.catalog()`); an argument must be a literal of the declared type; the whole
condition must be `bool`. A refusal is a `WhenError` naming the column (or, for the table form, the path
`when.all[1].op`) and, for a misspelt fact, argument or function, the nearest name.

Limits, each with a visible stop: source 512 characters, AST depth 16, 128 terms, lists of 32, strings of
256, names of 64.

## Three values

A term over an UNAVAILABLE fact is unavailable. Kleene logic: `false and ?` is false, `true or ?` is true,
`not ?` is unavailable, a comparison or arithmetic with `?` is unavailable, `x / 0` and `ratio(x, 0)` are
unavailable. `decide` answers `fire` (true), `skip` (false) or `unavailable`; a condition that cannot be
decided never fires, and says which fact it could not read. Facts a decided term does not need are not
asked for (no git call for them).

## Forms

* text, `facts.main_red == false and facts.open_bugs >= 3`;
* the declarative table (`schedule_fields.check_when`): `all`/`any`/`not`/`{fact, op, value}` -- compiled to the
  SAME AST, so the two render and evaluate alike;
* the stored expression, `when = { expr = "facts.main_red == false" }`.

`Compiled.echo()` is the canonical text, the facts it reads, and its size: what `schedule preview` shows.

## Where it is wired (SJ-when-wiring)

* **Definition time.** `core.schedule_fields.check_when` checks the shape (the table, or `{expr = "..."}`
  with at most 512 characters); `services.schedule_fields` injects `jobwhen_grammar.check`, so a misspelt
  fact, argument or type is refused when the job is added or edited, naming the column or the path.
* **Echo.** `ddflow schedule preview when "<condition>"` prints the canonical text, the facts it reads and
  its size, writing nothing; `schedule add`/`edit` echo the same beside the next fire times; `list`,
  `show` and `search` carry the canonical text as `condition` (`show` prints it as `when`).
* **The tick decides before it claims.** For a due occurrence, after the runner, pause and overlap checks
  and before the claim: `fire` claims and runs; `skip` (false) records NOTHING and the occurrence stays
  due, so a later tick fires it once the condition holds (still bound by grace and misfire); `unavailable`
  (a fact that cannot be read, or a stored condition that no longer compiles) records
  `skipped(condition unavailable: ...)` once per run key and never fires. A job without a condition reads
  no fact. Each job's decision has its own `FactCtx` (per-job facts are cached per context), bounded by
  `[scheduler] facts_max_git_calls`. `schedule run` (a manual run) does not consult the condition.
