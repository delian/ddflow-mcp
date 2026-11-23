# Lane io log: what a launched lane was told and said

A restart kills every lane and wipes /tmp. For each lane ddflow launches itself (the headless
driver), it keeps an append-only log in the lane's durable work directory,
`.ddflow/local/work/<lane>/io.jsonl`: the prompt it was given, every line of its output and error
stream, its start and its exit. Secrets are redacted BEFORE a line is written (the keys ddflow
injected, and the session's secret patterns). Each frame has a sequence number and a hash that
chains it to the one before, so a torn tail, an edited or a removed frame is detected; the head of the
chain is also noted in the event log every `anchor_interval_s`, so a cut-off tail is detected too. The log is
bounded: it rotates at `[lane_io] max_bytes`, keeps `max_segments` files and marks what it dropped.

    ddflow lanes log <lane>                 the assignment, the newest frames that fit the token budget
    ddflow lanes log <lane> --tail 100      more frames (still within --max-tokens)
    ddflow lanes log <lane> --kind stderr   only errors (kinds: in out meta stdout stderr prompt start exit)
    ddflow lanes log <lane> --text "FAILED" only frames holding the text
    ddflow lanes log <lane> --since 480     only frames after seq 480 (CLI only)
    ddflow lanes log <lane> --check         walk the whole chain and the anchor in the event log
    ddflow config lane_io.max_bytes 8388608 keep more per file (also: max_segments, retention_days, enabled)

MCP: `ddflow_lanes view=log lane=<lane>` with `tail`, `kind`, `text`, `check` (`--since` and `--max-tokens` are CLI
only, to keep the tool list short; the size cap on MCP is `lane_io.max_tokens`).
Frames written by an owner that was since taken over (`ddflow lanes adopt`) are marked FENCED.
Exit 2 when the lane has no log. Not covered: harness subagents that ddflow did not launch (their
transcripts are read by the transcript reader), and typed terminal input (not captured unless `pty_sup.log_input`; lanes under the pty supervisor, `ddflow help lane-pty`, write
this same log).

Ask your agent, in plain words:

- "What was lane rs-l2 doing when the machine restarted?"  (it runs `ddflow lanes log rs-l2`)
- "Show me only the errors that lane hit."  (it runs `ddflow lanes log rs-l2 --kind stderr`)
- "Has the log of that lane been tampered with?"  (it runs `ddflow lanes log rs-l2 --check`)
- "Stop keeping lane logs in this project."  (it sets `lane_io.enabled` to `false`)

More: docs/ddflow/lane-io-log.md.
