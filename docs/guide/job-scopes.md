# A job's scope ends with the job

A detached job (`ddflow job`, a lane's headless run) runs in a transient systemd user scope of its
own (`[lanes].job_unit`). When the job's command has ended and its exit line is written, the
wrapper stops that scope (`systemctl --user stop --no-block <unit>.scope`), so a child the command left
behind (a companion daemon it started, a `setsid` helper) no longer keeps the scope loaded for days.
Only the unit the launch itself made is stopped (a `ddflow-job-` name of plain unit-name characters;
anything else is left alone), and a nested job has a scope of its own and is unaffected. The plain
`setsid` launch (no systemd) has no scope and changes nothing.

Limit, stated honestly: a companion daemon that a job started now ends with that job's scope and the
next job starts it again. Running a shared daemon in a unit of its own (`ddflow-daemon-<tool>`, so
that concurrent jobs share one) needs the companion descriptor to say how its daemon starts and
stops: that is PC-companion-lifecycle, not done here.

The stop is queued without blocking (`--no-block`) after the exit line is in the log. The job's exit
status is that LOG line (`ddflow job status`), not the wrapper process's own status: the scope's stop
may end the wrapper before its last statement.

## Gate runs of the suite are contained too

The `unit_tests` and `ci` gate commands (and the base-red probes, which run the same gate) now
take the same suite scope `ddflow ci run` uses (`[ci].suite_scope`: `auto`, `required`, `off`).
The scope is stopped when the run ends, whatever its outcome. With `required` and no systemd the
gate is `unavailable` and never runs uncontained. A gate that is itself `ddflow ci run` is not
wrapped twice.
