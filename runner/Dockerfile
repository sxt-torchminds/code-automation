# syntax=docker/dockerfile:1
# Runner image: Odoo 20 (the exact image the Odoo 20 Gate 2 checks run against) + Claude Code + git + GitHub CLI,
# plus the Odoo 16 source (read-only, for the agent) from the same pinned image the Odoo 16 sandbox runs.
# Build context = repository root (see docker-compose.yml).
# Every base image and tool version is pinned: change a pin only on purpose, then re-run the self-test.

# ---- Stage 1: Node.js and Claude Code, from the official Node image (no install script piped to bash) ----
FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS node
ARG CLAUDE_CODE_VERSION=2.1.351
RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} && npm cache clean --force

# ---- Stage 2: the Odoo 16.0 source, from the image the Odoo 16 Gate 2 sandbox runs (runner/Dockerfile.gate2-16) ----
FROM odoo:16.0@sha256:0f36a5002a200bb1649771c2cb9403ca5392d7ac4bb23f9ad500b339df3f5a3a AS odoo16

# ---- Stage 3: the secret scanner (one program without dependencies), from its project's own image, v2.0.3 ----
FROM ghcr.io/betterleaks/betterleaks:v2.0.3@sha256:71cbc4c4a4e5778ee99f178c0ddd1cfd5c7df2619c95b159fe3514e0dab27cf3 AS betterleaks

# ---- Stage 4: what the runner is built on ----
FROM odoo:20.0@sha256:6db78f0b6876775dca62bd693b847e589b0c6b9c49ff5dea3a805c0f614d0655 AS base

USER root
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    HOME=/home/runner

# git (repos), pandoc (FS/TS documents to markdown), tini (clean process handling), GitHub CLI (pull requests)
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git pandoc python3-venv tini \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

# ---- Stage 5: which code this is (runner/code_version.py): the Git commit, and whether these files differ from it ----
# Only its answer goes into the image, never the repository. ".gi[t]": a folder without .git builds too, as "commit not known".
FROM base AS code-version
COPY runner/code_version.py .gi[t] /git/
COPY .gitignore .gitattributes /src/
COPY contract/ /src/contract/
COPY runner/ /src/runner/
COPY adapters/ /src/adapters/
COPY playbooks/ /src/playbooks/
COPY templates/memory/ /src/templates/memory/
RUN python3 /git/code_version.py /git /src | tee /CODE_VERSION

# ---- Stage 6: the runner ----
FROM base

# Gate 2 tools, each in its own virtual environment, so the system Python that Odoo runs on is never changed
# (pip into the system Python would replace packages Odoo depends on):
#  - coverage: sees the system packages (--system-site-packages) so it can run Odoo; it has no dependencies
#    of its own, so nothing Odoo uses is shadowed
#  - the lint: OCA's tools in a folder only adapters/odoo/lint/lint.py uses, every package pinned with its checksum
RUN python3 -m venv --system-site-packages /opt/venvs/coverage \
 && /opt/venvs/coverage/bin/pip install --no-cache-dir coverage==7.18.0 \
 && ln -s /opt/venvs/coverage/bin/coverage /usr/local/bin/coverage

COPY adapters/odoo/lint/requirements-20.0.txt /tmp/
RUN /opt/venvs/coverage/bin/pip install --no-cache-dir --no-deps --require-hashes --target /opt/lint -r /tmp/requirements-20.0.txt \
 && rm /tmp/requirements-20.0.txt

# The Odoo 16.0 source the agent reads for Odoo 16 clients (never run here: Odoo 16 builds run in odoo-check-16)
COPY --from=odoo16 /usr/lib/python3/dist-packages/odoo /opt/odoo/16.0/odoo

# Node.js + Claude Code from stage 1
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s /usr/local/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude \
 && claude --version

# The secret scanner: nothing is pushed to GitHub without it (runner/secret_scan.py)
COPY --from=betterleaks --chmod=755 /usr/bin/betterleaks /usr/local/bin/betterleaks
RUN betterleaks --version

# Folders the runner writes to belong to the unprivileged "odoo" user. The service code belongs to root,
# so neither the runner nor the agent can change it.
# /refs is the OCA library; only the oca-sync service mounts it writable (everyone else read-only).
RUN mkdir -p /home/runner/.claude /work /refs \
 && chown -R odoo:odoo /home/runner /work /refs
COPY contract/request.schema.json contract/result.schema.json /runner/contract/
COPY runner/app.py runner/simulate.py runner/stages.py runner/deployment.py runner/glossary.py runner/checklist.py runner/traceability.py runner/check_server.py runner/refs_sync.py \
     runner/secret_scan.py runner/secret-scan.toml runner/code_version.py runner/agent_checks.py /runner/
# The image's "git" checks the options of the agent's read-only commands, then starts the real one (/usr/bin/git)
COPY --chmod=755 runner/git_guard.py /usr/local/bin/git
COPY runner/prompts/ /runner/prompts/
COPY adapters/ /runner/adapters/
COPY playbooks/ /runner/playbooks/
# The starter of a client's glossary: its text, and its example rows, which are never a client's words (runner/glossary.py)
COPY templates/memory/ /runner/templates/memory/

COPY --from=code-version /CODE_VERSION /runner/CODE_VERSION

ARG FRAMEWORK_VERSION=dev
ENV FRAMEWORK_VERSION=${FRAMEWORK_VERSION}
LABEL org.opencontainers.image.title="code-automation runner" \
      org.opencontainers.image.version="${FRAMEWORK_VERSION}"

USER odoo
WORKDIR /home/runner
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "/runner/app.py"]
