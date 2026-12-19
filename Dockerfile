# ── Stage 1: Builder ────────────────────────────────────────────────
# Base image pinned by digest (immutable); to bump, update both FROM lines
# together — they must be the same python:3.11-slim digest.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS builder
WORKDIR /build
COPY requirements.lock .
# Third-party runtime dependencies come ONLY from the hash-verified lock —
# no unpinned PyPI resolution during the build.
RUN pip download --no-cache-dir --require-hashes --only-binary=:all: \
        --dest /wheelhouse -r requirements.lock
COPY pyproject.toml .
COPY npg_mcp/ npg_mcp/
COPY __init__.py .
# Build the project wheel without build isolation: setuptools/wheel come from
# the digest-pinned base image, and dependencies are already in the lock.
RUN pip wheel --no-cache-dir --no-build-isolation --no-deps --wheel-dir /wheelhouse .

# ── Stage 2: Runtime ────────────────────────────────────────────────
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
RUN useradd -m -s /bin/bash appuser
WORKDIR /app
COPY --from=builder /wheelhouse /wheelhouse
COPY requirements.lock .
# Install exactly the locked, hash-verified wheels — no index access, no
# dependency resolution at image build time.
RUN pip install --no-cache-dir --no-index --no-deps --find-links /wheelhouse \
        -r requirements.lock && \
    pip install --no-cache-dir --no-index --no-deps --find-links /wheelhouse npg-mcp
USER appuser
ENV MCP_TRANSPORT=http
EXPOSE 8081
CMD ["python", "-m", "npg_mcp.main"]
