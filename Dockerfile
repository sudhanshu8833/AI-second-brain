# The second-brain bot as one small container: Python 3.12, ffmpeg, and a whisper.cpp binary
# plus the base.en model baked in, so voice notes work with no setup on the host.
# Runbook: DEPLOY.md.

ARG PYTHON_IMAGE=python:3.12-slim

# --- whisper.cpp, built from source; only the binary and the model leave this stage ---
FROM ${PYTHON_IMAGE} AS whisper

ARG WHISPER_TAG=v1.9.6
ARG WHISPER_COMMIT=96ec4d9823e9d0211944172da35f9f29134af990
ARG WHISPER_MODEL_SHA1=137c40403d78fd54d454da0f9bd998f78703390c
# Parallel compile jobs. 1 keeps the compile from squeezing the live site on the 2 GB box;
# pass --build-arg BUILD_JOBS=4 on a bigger machine. Only the first build compiles: later
# builds reuse this stage from the build cache.
ARG BUILD_JOBS=1
# x86_64 only: the SIMD the binary may use. Every EC2 t3 (and any x86 CPU from the last decade)
# has the AVX2 family; without it ggml falls back to slow SSE code. For a CPU or emulator
# without AVX (Rosetta on macOS 14 has none) pass the same flags with =OFF, plus
# -DGGML_BMI2=OFF.
ARG WHISPER_X86_FLAGS="-DGGML_AVX=ON -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON"
ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone --depth 1 --branch "${WHISPER_TAG}" https://github.com/ggml-org/whisper.cpp . \
    && test "$(git rev-parse HEAD)" = "${WHISPER_COMMIT}"

# Static libraries, so whisper-cli is one self-contained file. No -march=native: the image may
# be built on one machine and run on another.
RUN set -eux; \
    cpu_flags=""; \
    if [ "${TARGETARCH:-$(dpkg --print-architecture)}" = "amd64" ]; then \
        cpu_flags="${WHISPER_X86_FLAGS}"; \
    fi; \
    cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF \
        -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_SERVER=OFF ${cpu_flags}; \
    cmake --build build -j "${BUILD_JOBS}" --config Release --target whisper-cli; \
    strip build/bin/whisper-cli

RUN curl -fsSL -o /src/ggml-base.en.bin \
        https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin \
    && echo "${WHISPER_MODEL_SHA1}  /src/ggml-base.en.bin" | sha1sum -c -

# --- the bot ---
FROM ${PYTHON_IMAGE}

# ffmpeg decodes Telegram's OGG/Opus voice notes; tzdata backs zoneinfo; libgomp is whisper's
# OpenMP runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=whisper /src/build/bin/whisper-cli /usr/local/bin/whisper-cli
COPY --from=whisper /src/ggml-base.en.bin /opt/whisper/ggml-base.en.bin

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# The migrations are found relative to the source tree (store/db.py), so the package is
# installed editable from /app rather than copied into site-packages.
WORKDIR /app
COPY pyproject.toml README.md ./
COPY migrations ./migrations
COPY second_brain ./second_brain
RUN pip install -e . && python -m compileall -q second_brain

# Never root. /data holds the SQLite database and the photos; mount a volume there.
RUN useradd --uid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin sb \
    && mkdir -p /data \
    && chown sb:sb /data
USER sb

# Defaults for the container; the server .env sets the secrets and may override any of these.
ENV SB_DB_PATH=/data/sb.sqlite \
    SB_TZ=Asia/Kolkata \
    SB_WHISPER_BIN=/usr/local/bin/whisper-cli \
    SB_WHISPER_MODEL=/opt/whisper/ggml-base.en.bin

VOLUME ["/data"]
CMD ["python", "-m", "second_brain"]
