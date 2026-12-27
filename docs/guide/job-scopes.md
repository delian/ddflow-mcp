# A job's scope ends with the job

A detached job (`ddflow job`, a lane's headless run) runs in a transient systemd user scope of its
own (`[lanes].job_unit`). When the job's command has ended and its exit line is written, the
wrapper stops that scope (`systemctl --user stop --no-block <unit>.scope`), so a child the command left
behind (a companion daemon it started, a `setsid` helper) no longer keeps the scope loaded for days.
Only the unit the launch itself made is stopped (a `ddflow-job-` name of plain unit-name characters;
anything else is left alone). The plain `setsid` launch (no systemd) has no scope and changes nothing.

A nested job normally has a scope of its own and is unaffected. Some work stays in the scope of the job
that started it: a recovery pass or a status report, a job whose own scope could not be made, a tmux
server that carries lanes. While such a nested job or any tmux server is alive in the scope, the wrapper
does not stop it: nothing that ddflow runs is killed because the job around it ended. The scope then goes
when its last process does, so a daemon left behind beside such work keeps it loaded until that daemon
ends or you stop the scope (`systemctl --user stop <unit>.scope`). A scope also stays when the
wrapper cannot read what is in it: the process list, or a process that is still there.

The wrapper looks once, when the job's command has ended. A helper the command left behind is what the
stop is for: anything it starts after that look goes with it.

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
