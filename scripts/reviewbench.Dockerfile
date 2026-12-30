FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gh git npm \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /reviewer
COPY pr_reviewer ./pr_reviewer
COPY scripts ./scripts
ENV PYTHONDONTWRITEBYTECODE=1 GIT_NO_LAZY_FETCH=1 npm_config_registry=https://registry.npmjs.org/
ENTRYPOINT ["python", "-m", "scripts.reviewbench"]
