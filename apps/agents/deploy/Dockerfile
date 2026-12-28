FROM python:3.15-slim-bookworm@sha256:703fe652e2a2e47adbeaad9e7513221004a80f013c7c2e01a5ddccf2854c43cc
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/qbt
COPY apps/platform/requirements.lock /tmp/platform-requirements.lock
RUN awk '/^[A-Za-z0-9_-]+==/ { keep = /^(psycopg|psycopg-binary|typing-extensions)==/ } keep && !/^ *#/ { print }' /tmp/platform-requirements.lock > /tmp/agents-requirements.lock \
    && grep -q '^psycopg==' /tmp/agents-requirements.lock \
    && grep -q '^psycopg-binary==' /tmp/agents-requirements.lock \
    && python -m pip install --no-cache-dir --require-hashes -r /tmp/agents-requirements.lock \
    && rm -f /tmp/*requirements.lock \
    && install -d -o 10001 -g 10001 /var/lib/qbt-agents
COPY apps/agents/ apps/agents/
USER 10001:10001
CMD ["python", "-m", "apps.agents.deploy.supervisor", "supervise"]
