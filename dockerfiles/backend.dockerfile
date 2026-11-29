# syntax=docker/dockerfile:1
ARG PYTHON_VERSION=3.15
ARG PNPM_VERSION=12.23.0
ARG UV_VERSION=0.13.10
ARG DUCKDB_VERSION=2.0.1

FROM duckdb/duckdb:${DUCKDB_VERSION} AS duckdb
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM ghcr.io/pnpm/pnpm:${PNPM_VERSION} AS frontend-builder
WORKDIR /frontend
COPY frontend/.nvmrc ./
RUN pnpm runtime set node "$(cat .nvmrc)" -g
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN pnpm fetch
COPY frontend/ ./
RUN pnpm install -r --offline && pnpm run build

FROM python:${PYTHON_VERSION}-slim AS runtime

ENV TZ=Asia/Seoul \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/usr/local

RUN --mount=type=cache,target=/var/cache/apt --mount=type=cache,target=/var/lib/apt \
    apt-get update && apt-get install --no-install-recommends -y \
        git file sqlite3 jq xxd poppler-utils binutils binutils-multiarch xz-utils zstd bzip2 unzip libarchive-tools \
        mediainfo libxml2-utils ripgrep catdoc protobuf-compiler hdf5-tools \
    && rm -rf /var/lib/apt/lists/*

COPY --from=duckdb /duckdb /usr/local/lib/duckdb/duckdb
COPY --chmod=755 dockerfiles/duckdb.sh /usr/local/bin/duckdb
RUN /usr/local/lib/duckdb/duckdb -no-init -c "SET extension_directories=['/opt/duckdb/extensions']; INSTALL sqlite; INSTALL excel;" \
    && chmod -R a+rX /opt/duckdb \
    && mkdir -p /run/kbstore && chown 1000:1000 /run/kbstore

WORKDIR /app

COPY --from=uv /uv /uvx /bin/
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-install-project --no-dev

COPY backend/ ./backend/
COPY --from=frontend-builder /frontend/dist/index.html ./backend/frontend/index.html

RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

ARG GIT_COMMIT=""
ENV GIT_COMMIT=${GIT_COMMIT}

EXPOSE 8006
CMD ["python", "-m", "backend"]
