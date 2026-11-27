# Other-family re-review: fix-Bd07c080a0c

Follow-up record under D-author-model-sweep-2026-11-27 (task AUM-rr-fix-Bd07c080a0c). The original
item's gates are not rewritten.

| field | value |
|---|---|
| change | merge 6f7cf4aea (9143353..6f7cf4a), schedule.signals backpressure governs fixed parallelism |
| recorded author | claude-sonnet-5-5 |
| real author | DeepSeek-V4-Pro-0813 (kilo) |
| original same-family review | rubber_duck and critic by lan-deepseek-v4-pro |
| re-review panel | ddflow review --commit 6f7cf4aea --gate rubber_duck,critic, author family deepseek: gemini-3.5-flash-lite (google) clean on rubber_duck, 1 critic finding refuted (time.time default predates the change); lan-deepseek-v4.1-flash (same family, not counted) 3 + 1 findings, not triaged here, among them that fixed mode can get floor max_parallel_min above ceiling max_parallel_tasks (e.g. 2 over 1); kimi-k3, kimi-k3.1-pro, grok-4.7 unavailable (weekly quota, blocked key, no credits) |
| deeper cross-family pass | roborev job 5527 (kilo, Kimi-K3.1-Pro, moonshot): Fail, 2 low findings, both confirmed by reading the help, workflow remedies and doctor notes |
| outcome | 2 confirmed defects, filed as one bug |
| bugs | B4a86a31cf4 (help, workflow remedies and doctor still call fixed parallelism an exact limit) |
