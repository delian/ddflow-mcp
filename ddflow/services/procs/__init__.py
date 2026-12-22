"""The process ledger and reaper (PROC-ledger-reaper): who ddflow started, and what it may stop.

`ledger` records and folds the `proc.*` events; `reaper` decides, from ownership and never from
a command pattern, which recorded processes are orphans and stops them. The guide is
`docs/guide/procs.md`.
"""
