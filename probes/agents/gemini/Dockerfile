FROM node:22-bookworm-slim
RUN apt-get update -qq && apt-get install -y -qq git ca-certificates python3 && rm -rf /var/lib/apt/lists/*
RUN npm install -g @google/gemini-cli@0.71.1 > /tmp/npm-install.log 2>&1 && npm ls -g --depth=0 >> /tmp/npm-install.log
RUN useradd -m -u 10001 probe
USER probe
ENV HOME=/home/probe
