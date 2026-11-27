FROM ubuntu:22.04
RUN apt-get update -qq && apt-get install -y -qq git ca-certificates python3 && rm -rf /var/lib/apt/lists/*
COPY agent-cli-package.tar.gz /tmp/agent.tgz
RUN mkdir -p /opt/cursor-agent && tar --strip-components=1 -xzf /tmp/agent.tgz -C /opt/cursor-agent && rm /tmp/agent.tgz \
    && ln -s /opt/cursor-agent/cursor-agent /usr/local/bin/agent && ln -s /opt/cursor-agent/cursor-agent /usr/local/bin/cursor-agent
RUN useradd -m -u 10001 probe
USER probe
ENV HOME=/home/probe
