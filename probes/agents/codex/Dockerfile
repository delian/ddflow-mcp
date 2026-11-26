FROM ubuntu:22.04
RUN apt-get update -qq && apt-get install -y -qq git ca-certificates python3 bubblewrap && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 10001 probe
COPY codex /usr/local/bin/codex
RUN chmod 0755 /usr/local/bin/codex
USER probe
ENV HOME=/home/probe
