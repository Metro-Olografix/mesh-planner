# ── Stage 1: build SPLAT! ─────────────────────────────────────────────────────
FROM docker.io/library/python:3.12-slim AS splat-builder

RUN apt-get update && apt-get install -y \
    build-essential \
    g++ \
    libbz2-dev \
    git \
    && rm -rf /var/lib/apt/lists/*

# Pinned commit; fetched by SHA because `git clone --branch` only takes refs
ARG SPLAT_COMMIT=08f06f56470a8361a5609503a6b1cb02f07f48dc
WORKDIR /build/splat
RUN git init -q . && \
    git fetch --depth=1 https://github.com/jmcmellen/splat "$SPLAT_COMMIT" && \
    git checkout -q FETCH_HEAD
# Drop -march so gcc targets its portable baseline (x86-64 / armv8-a). The script
# passes `uname -m`, which gcc rejects on arm64 (aarch64 is not a valid -march).
# configure prompts: (8) MAXPAGES 64 for standard, (4) MAXPAGES 16 for HD
RUN chmod +x build configure install utils/build utils/install && \
    sed -i.bak 's/-march=\$cpu//g' build && \
    printf "8\n4\n" | ./configure

# ── Stage 2: runtime ──────────────────────────────────────────────────────────
FROM docker.io/library/python:3.12-slim

RUN apt-get update && apt-get install -y \
    libbz2-dev \
    gdal-bin \
    libgdal-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# SPLAT! binaries
COPY --from=splat-builder /usr/local/bin/splat /app/splat
COPY --from=splat-builder /usr/local/bin/splat-hd /app/splat-hd
COPY --from=splat-builder /usr/local/bin/srtm2sdf /app/srtm2sdf
RUN ln -s /app/srtm2sdf /app/srtm2sdf-hd

COPY backend/app/ app/
COPY backend/alembic.ini .
COPY backend/alembic/ alembic/

# Unprivileged user, so the pod can use the "restricted" Pod Security profile.
# The app only writes to /tmp and to the tile cache / custom assets volumes.
RUN groupadd --gid 10001 app && \
    useradd --uid 10001 --gid app --home-dir /tmp --no-create-home app
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
USER 10001

# X-Forwarded-For is handled by the app alone (TRUSTED_PROXIES)
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
