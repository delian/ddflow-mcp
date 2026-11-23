"""The lane pty supervisor (RS-pty-supervisor): a small ddflow-owned daemon that holds a lane's pty.

`spec` (the files), `wire` (the socket protocol), `server` (the loop), `daemon` (start from a spec;
`python -m ddflow.services.ptysup <spec> [--daemonize]`), `client` (attach, send, status, signal)
and `launch` (start one detached, in its own systemd unit). Docs: docs/ddflow/lane-pty.md.
"""
