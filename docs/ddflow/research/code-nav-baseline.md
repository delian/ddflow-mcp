# What code navigation costs the agents (NAV-baseline)

Measured on 2027-01-01 over the local transcripts of this project, totals only
(D-code-graph-answers-2026-11-30, Q4ae897066f). No text, name or path of a transcript is in this file.

## Result

**Looking at code carries 15.6 % of what the agents spend at the least, and about 22 % by the estimate.** The
stop rule (below 10 % the graph work is closed) does not apply, on any of the three figures.

| Share of all weighted units | low | estimate | high |
|---|---|---|---|
| all agents | 15.6 % | 22.4 % | 38.6 % |
| lead | 1.1 % | 3.1 % | 12.1 % |
| subagents | 17.0 % | 24.2 % | 41.2 % |
| all agents, since 2026-12-18 | 14.1 % | 23.2 % | 43.9 % |

* **low**: calls that do nothing but look at code.
* **high**: also every mixed shell command (one that looks at files and does something else), in full.
* **estimate**: mixed commands by the part of their commands that look at code.

Basis: 1,069 transcripts, 6,495 million weighted units (1 unit = one input token without cache), 91 % of
them from subagents.

## What agents look at

The first two rows make up the high figure. The last two are not part of any figure above.

| What was read | calls | tokens added | share |
|---|---|---|---|
| code, and nothing else done | 20,612 | 40.1 M | 15.6 % |
| mixed commands | 52,673 | 45.0 M | 23.0 % |
| output of runs (logs) | 7,658 | 9.8 M | 2.9 % |
| documentation | 1,178 | 5.9 M | 0.9 % |

* **Whole files of code are 1 %** (474 reads, part of the first row). The agents already read pieces:
  searches and line ranges. A tool that saves whole-file reads saves next to nothing here.
* **The same look at an unchanged file is almost never repeated**: 120 times within one agent (one of
  them after a compaction) and 9 times across agents, together about 0.02 %. A cache of exact reads saves
  nothing. Overlapping line ranges, and looks inside mixed commands, are not recognised as repeats.
* **Reports of research agents** are 2,311 tokens on average. Looking at code is 13 % of what those
  agents spend (estimate 19 %); of implementers 17 % (25 %), of reviewers 23 % (32 %).

So the cost is not reading too much at once, or twice. It is many small looks, each carried along and
paid for again in every later call.

## How it is measured

`scripts/token_report.py` (the part in `scripts/token_nav.py`): `python3 -I scripts/token_report.py DIR`.

* **Price.** Each call's price is laid on what its context holds: what is new at the price of a cache
  write, the rest at what the call paid for the rest. What was read is paid for until a compaction.
  Weights per token: input 1, cache read 0.1, cache write 1.25 (5 minutes) or 2 (1 hour), output 5.
* **Shell commands.** They are where agents look at code: the 60 newest transcripts hold 41,862 shell
  calls and 468 of the file-reading tool. A command counts as looking at code when everything in it only
  shows files (`grep`, `sed -n`, `cat`, `git show` ..., also through filters such as `head`). One that
  also writes, runs or deletes something is mixed.
* **Size of a token.** Measured: 2.25 bytes, from what the context grew by after one large result. The
  script had assumed 4.

How much the result depends on these:

| If instead | low | estimate |
|---|---|---|
| a cache read costs 0.05, as for some models (B11b4fdf52e) | 15.3 % | 22.1 % |
| a token had 4 bytes (rules of the first version) | 8.7 % | 13.4 % |

The low figure passes 10 % only with the measured size of a token. So that was checked: the estimated
pieces make up 78 % of the real context at the median (2,257 calls) and never more than all of it. The
rest is what every agent starts with, about 25,000 tokens.

## Found on the way

**1,025 of 2,094 transcript files are copies of others.** The script counted them twice; now it leaves a
file out when one other holds every entry of it, and says how many those were. Sums that it gave before,
such as those in `token-spend.md`, may hold copies too; they were not worked out again. Here the shares
hardly changed.

## Limits

* One project and one harness. Transcripts of codex, opencode and kilo are reported as unavailable, not
  as zero: the script cannot read them.
* Which commands look at code is decided by rules that are tested on made-up commands. Real ones were not
  read for it, since the consent is for totals only. The rules do not know every form that a shell
  allows. Three rounds of corrections, some eighty forms, moved the low figure between 15.2 % and 15.9 %;
  two further rounds of corrections, each measured before and after on the same transcripts, moved none of
  the three figures by 0.1 points. The forms known to be still read wrongly are filed as
  B-token-nav-rare-shell-forms: `\2>`, a lone `2>file` after another command, `(...)` before a `|`,
  `-fFILE`, a later filter that names a file of its own, `sed -n 'w f'`, `sed` with a script from a file
  (`-f`, `--file`) that writes, `cat <>f` when that makes the file, `echo` or `printf` of a `$` that quotes or
  a `\` keep as a letter, and a variable that is exported, set for one command only, or set from itself.
  How often they occur was searched for; that also counts calls that are read well. The calls found are
  3.3 % of 134,868 shell calls. They hold 2.0 % of the bytes that all shell calls returned. Of these 2.0
  points, 1.4 are variables set from a file, 0.4 a `$` in single quotes, and under 0.2 all others together. So
  they cannot bring the low figure near 10 %.
* `echo "$(cat f)"` counts as mixed, although all it does is show a file: what was printed inside `$(...)`
  is not followed. That can only make the low figure too low. It is filed in the same bug.
* Reads that were repeated after an agent was resumed or replaced are not told apart from others.
* It says what navigation costs, not what a tool would save. That is the question of NAV-bench.
