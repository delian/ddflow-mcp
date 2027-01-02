# Scoreboard: operator decisions, 2026-12-17 and 2027-01-02

Eight questions, each answered by the operator. The answers are quoted as given; each is a decision
record with the id shown. Source of the questions: the scoreboard study of 2026-12-17 (research note
R-scoreboard-2026-12-17, its section 7). The tasks are `SB-*` in P-perf-metrics.

| Question | Answer, verbatim | Asked as | Record |
| --- | --- | --- | --- |
| What was meant by "burnout rate" over time? | "Burndown and burn-up (remaining and completed work over time); a load report for lanes and for me comes later" | Qbb43e5c054 | D-scoreboard-burndown |
| What is a sprint in ddflow? | "No sprints: report by week, phase and milestone only" | Qb321a93918 | D-scoreboard-no-sprints |
| What counts as a feature? | "Everything that is not a bug fix, a gate follow-up, a doc or research, set by a mapping knob (kinds and tags)" | Q7c6931c238 | D-scoreboard-feature |
| File the tasks, and when do they start? | "File all 14 now; start nothing until after the stress test" | Q8cf4b8a489 | D-scoreboard-order |
| What does a scoreboard show when asked for without details? | "8 weeks, compact" | Q705c6a38cd | D-scoreboard-default |
| How is it asked for? | "Add 'score' once there is room, fallback until then" | Q4e13d0d021 | D-scoreboard-view-word |
| Does ddflow deliver it by itself? | "On request, plus one line a week" | Qf504745db8 | D-scoreboard-delivery |
| Is it part of the periodic status report and of SCOREBOARD.md? | "No, off unless I turn it on" | Q87058e6579 | D-scoreboard-status-section |

The first four were answered on 2026-12-17, the others on 2027-01-02.

## What follows for the tasks

- **Order.** `HYB-kilo-stress-test` is open, so `SB-series` needs it, and every other scoreboard task
  comes after `SB-series`.
- **The default answer.** The period setting ships as 8 weeks. Without a kind, the compact scoreboard is
  shown (`SB-chat`).
- **The view word.** `view=summary kind=score` works from the start and costs nothing at session start.
  `view=score` is added when it fits under the ceiling for session-start text, which
  `tests/test_session_start_budget.py` holds: 34,100 tokens on 2027-01-02. The task measures the cost; this answer
  does not raise the ceiling (`SB-chat`, `SB-ask`).
- **The weekly line.** One line a week is delivered by itself. It is not the section of the status
  report: that section and `SCOREBOARD.md` ship off, and a setting turns them on (`SB-doc`).
- **No sprints.** `SB-period` reports by week, phase and milestone. The study's `SB-timebox` is not filed.

## Points of the study that had no question of their own

- **Length and first day of a sprint:** falls away with "No sprints". The day a week starts on is a setting.
- **The first form of output:** text in the chat, as the operator asked for in the request itself ("if the
  user can ask the prompt and the prompt gives some report in text too").
- **The phase:** the tasks were filed in P-perf-metrics, as the study recommended. The operator was not
  asked about it.
