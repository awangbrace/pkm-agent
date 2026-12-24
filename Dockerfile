FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PKM_STATE_DIR=/data/state

WORKDIR /app

# Install package and all optional extras (docs + feishu-ws)
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY skills ./skills
COPY prompts ./prompts
COPY templates ./templates
COPY docs ./docs

RUN pip install --no-cache-dir ".[all]" \
    && useradd -m -u 1000 pkm \
    && mkdir -p /data/state /data/vault \
    && chown -R pkm:pkm /app /data

USER pkm

EXPOSE 8765
VOLUME ["/data/state"]

CMD ["pkm-agent-web", "--host", "0.0.0.0", "--port", "8765", "--state-dir", "/data/state"]
