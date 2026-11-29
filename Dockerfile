# FinAgentBench: reproducible environment, verifier and experiments.
FROM python:3.12-slim

# Pinned uv, same version used in development.
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /uvx /bin/

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

# Dependencies first (cached layer), exactly as locked.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project

# Then the project itself.
COPY src ./src
COPY tests ./tests
COPY docs ./docs
RUN uv sync --frozen

ENV PATH="/app/.venv/bin:$PATH"

# Never bake credentials into the image: ANTHROPIC_API_KEY is injected at runtime only.
ENTRYPOINT ["finagentbench"]
CMD ["--help"]