# What code navigation costs the agents (NAV-baseline)

Measured on 2027-01-01 over the local transcripts of this project, totals only
(D-code-graph-answers-2026-11-30, Q4ae897066f). No text, name or path of a transcript is in this file.

## Result

**Looking at code carries at least 15 % of what the agents spend, and about 23 % by the estimate.** The
stop rule (below 10 % the graph work is closed) does not apply, on any of the three figures.

| Share of all weighted units | low | estimate | high |
|---|---|---|---|
| all agents | 15.2 % | 23.3 % | 38.7 % |
| lead | 1.2 % | 3.1 % | 10.9 % |
| subagents | 16.5 % | 25.2 % | 41.3 % |
| all agents, since 2026-12-18 | 13.5 % | 24.2 % | 43.7 % |

* **low**: calls that do nothing but look at code.
* **high**: also every mixed shell command (one that looks at code and does something else), in full.
* **estimate**: mixed commands by the part of their commands that look at code.

Basis: 1,049 transcripts, 6,416 million weighted units (1 unit = one input token without cache), 91 % of
them from subagents.

## What the share is made of

| What was read | calls | tokens added | share |
|---|---|---|---|
| code, pure | 19,782 | 39.4 M | 15.2 % |
| of it whole files of code | 468 | 2.8 M | 1.0 % |
| mixed commands | 52,101 | 46.2 M | 23.5 % |
| output of runs (logs) | 6,590 | 8.1 M | 2.4 % |
| documentation | 569 | 3.6 M | 0.5 % |

* **Whole-file reads are 1 %.** The agents already read pieces: searches and line ranges. A tool that
  saves whole-file reads saves next to nothing here.
* **The same look at an unchanged file is almost never repeated**: 122 times within one agent (one of
  them after a compaction) and 9 times across agents, together below 0.1 %. A cache of exact reads saves
  nothing. Overlapping line ranges of one file are not recognised as repeats, so this says nothing about
  them.
* **Reports of research agents** are 1,528 tokens on average (262 agents). Looking at code is 15 % of
  their own spend (estimate 22 %); of implementers 17 % (26 %), of reviewers 22 % (32 %).

So the cost is not reading too much at once or twice. It is many small looks, each carried along and paid
for again in every later call.

## How it is measured

`scripts/token_report.py` (the part in `scripts/token_nav.py`); `python3 -I scripts/token_report.py PROJECT_DIR`.

* **Price.** Each call's price is laid on what its context holds: what is new at the price of a cache
  write, the rest at what the call paid for the rest. What was read is paid for until a compaction.
  Weights per token: input 1, cache read 0.1, cache write 1.25 (5 minutes) or 2 (1 hour), output 5.
* **Shell commands.** They are where agents look at code: the 60 newest transcripts hold 41,862 shell calls
  and 468 of the file-reading tool. A shell command is navigation when every pipeline in it
  begins with a command that only looks at files (`grep`, `sed -n`, `cat`, `git show` ...).
* **Size of a token.** Measured: 2.25 bytes, from what the context grew by after one large result. The
  script had assumed 4. With 4 the low figure would be 8.7 % and the estimate 13.4 %, so the low figure
  depends on this measurement.
* **Check.** The estimated pieces make up 78 % of the real context at the median (2,257 calls) and never
  more than all of it. The rest is what every agent starts with, about 25,000 tokens.

## Found on the way

**1,010 of 2,059 transcript files are exact copies of others.** The script counted them twice; it counts
each message once now and says how many files it left out. Sums that it gave before, such as those in
`token-spend.md`, may hold copies too; they were not worked out again. Here the shares hardly changed.

## Limits

* One project and one harness. Transcripts of codex, opencode and kilo are reported as unavailable, not
  as zero: the script cannot read them.
* Which commands look at code is decided by rules that are tested on made-up commands. Real ones were not
  read for it, since the consent is for totals only.
* Reads that were repeated after an agent was resumed or replaced are not told apart from others.
* It says what navigation costs, not what a tool would save. That is the question of NAV-bench.
