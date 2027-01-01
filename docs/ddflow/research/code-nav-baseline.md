# What code navigation costs the agents (NAV-baseline)

Measured on 2027-01-01 over the local transcripts of this project, totals only
(D-code-graph-answers-2026-11-30, Q4ae897066f). No text, name or path of a transcript is in this file.

## Result

**Looking at code carries at least 16 % of what the agents spend, and about 23 % by the estimate.** The
stop rule (below 10 % the graph work is closed) does not apply, on any of the three figures.

| Share of all weighted units | low | estimate | high |
|---|---|---|---|
| all agents | 15.9 % | 22.9 % | 38.4 % |
| lead | 1.2 % | 3.0 % | 11.0 % |
| subagents | 17.3 % | 24.8 % | 41.0 % |
| all agents, since 2026-12-18 | 14.5 % | 23.8 % | 43.7 % |

* **low**: calls that do nothing but look at code.
* **high**: also every mixed shell command (one that looks at files and does something else), in full.
* **estimate**: mixed commands by the part of their commands that look at code.

Basis: 1,053 transcripts, 6,428 million weighted units (1 unit = one input token without cache), 91 % of
them from subagents.

## What agents look at

The first two rows make up the high figure. The last two are not part of any figure above.

| What was read | calls | tokens added | share |
|---|---|---|---|
| code, and nothing else done | 21,765 | 40.9 M | 15.9 % |
| mixed commands | 50,848 | 43.6 M | 22.5 % |
| output of runs (logs) | 6,386 | 8.7 M | 2.7 % |
| documentation | 1,047 | 5.1 M | 0.9 % |

* **Whole files of code are 1 %** (472 reads, part of the first row). The agents already read pieces:
  searches and line ranges. A tool that saves whole-file reads saves next to nothing here.
* **The same look at an unchanged file is almost never repeated**: 151 times within one agent (one of
  them after a compaction) and 9 times across agents, together about 0.02 %. A cache of exact reads saves
  nothing. Overlapping line ranges, and looks inside mixed commands, are not recognised as repeats.
* **Reports of research agents** are 2,311 tokens on average. Looking at code is 14 % of what those
  agents spend (estimate 20 %); of implementers 18 % (25 %), of reviewers 24 % (32 %).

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
| a cache read costs 0.05, as for some models (B11b4fdf52e) | 15.6 % | 22.6 % |
| a token had 4 bytes (rules of the first version) | 8.7 % | 13.4 % |

The low figure passes 10 % only with the measured size of a token. So that was checked: the estimated
pieces make up 78 % of the real context at the median (2,257 calls) and never more than all of it. The
rest is what every agent starts with, about 25,000 tokens.

## Found on the way

**1,013 of 2,066 transcript files are copies of others.** The script counted them twice; now it leaves a
file out when one other holds every entry of it, and says how many those were. Sums that it gave before,
such as those in `token-spend.md`, may hold copies too; they were not worked out again. Here the shares
hardly changed.

## Limits

* One project and one harness. Transcripts of codex, opencode and kilo are reported as unavailable, not
  as zero: the script cannot read them.
* Which commands look at code is decided by rules that are tested on made-up commands. Real ones were not
  read for it, since the consent is for totals only.
* Reads that were repeated after an agent was resumed or replaced are not told apart from others.
* It says what navigation costs, not what a tool would save. That is the question of NAV-bench.
