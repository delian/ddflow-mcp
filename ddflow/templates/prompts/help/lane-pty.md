# Lane pty supervisor: a lane that outlives its control agent

A small ddflow daemon holds a lane's terminal (a pty) in a systemd scope of its own. The lane keeps
running when the control agent that started it dies; every output byte goes through the lane's io log
even when nobody is attached; clients attach, detach, send and signal over a private socket in the
lane's work directory. One writer at a time; the rest read. The lane's owner and epoch are fenced: after
`ddflow lanes adopt` the old owner is refused. It does not survive a reboot or a user-manager stop.

    ddflow lanes pty <lane> --cmd "<command>"   start (command line only; the command is split, never run by a shell)
    ddflow lanes pty <lane>                     state, clients, the newest frames (token-bounded)
    ddflow lanes pty <lane> --attach            interactive; detach with Ctrl-backslash ([pty_sup] detach_key)
    ddflow lanes pty <lane> --text "go on"      send a line (a carriage return is added)
    ddflow lanes pty <lane> --kind redraw       SIGWINCH, so a full-screen program repaints
    ddflow lanes pty <lane> --kind stop         SIGTERM, then SIGKILL after [pty_sup] stop_grace_s
    ddflow config pty_sup.log_input true        also keep typed input in the log (off: it can hold passwords)

MCP: `ddflow_lanes view=pty lane=<lane>` with `text` (send) or `kind` (stop, redraw, status).
Exit 2 when the lane has no supervisor; exit 3 when a send or signal is refused (writer lease held,
stale epoch, lane ended). Raw replay can show stale screen state: an attach asks for a redraw.

Ask your agent, in plain words:

- "Run lane rs-9 so it survives a restart of my session."  (it starts the supervisor)
- "What is lane rs-9 showing?"  (it runs `ddflow lanes pty rs-9`)
- "Tell lane rs-9 to carry on."  (it sends the text)
- "Stop recording what I type into lanes."  (it sets `pty_sup.log_input` to `false`)

More: docs/ddflow/lane-pty.md.
