# syntax=docker/dockerfile:1
# Training image: the Rust environment built as a Python extension, plus
# PyTorch. Not built or run yet: treat it as a draft.
#
#   docker build -t hearth-train .
#   docker run --rm -it --gpus all --shm-size=8g -v "$PWD/runs:/work/runs" hearth-train
#
# PyTorch's Linux packages carry their own CUDA libraries, so the base image
# needs none; the host supplies the driver through the NVIDIA container runtime.
ARG PYTHON_IMAGE=python:3.14-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
# Mirrors, for networks where the defaults are slow:
#   --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
#   --build-arg RUSTUP_DIST_SERVER=https://rsproxy.cn
#   --build-arg RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup
#   --build-arg RUSTUP_INIT_URL=https://rsproxy.cn/rustup-init.sh
#   --build-arg CARGO_REGISTRY=sparse+https://rsproxy.cn/index/
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG RUSTUP_DIST_SERVER=https://static.rust-lang.org
ARG RUSTUP_UPDATE_ROOT=https://static.rust-lang.org/rustup
ARG RUSTUP_INIT_URL=https://sh.rustup.rs
ARG CARGO_REGISTRY=
ENV PATH=/root/.cargo/bin:$PATH
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl --proto '=https' --tlsv1.2 -sSf "$RUSTUP_INIT_URL" | sh -s -- -y --profile minimal \
    && if [ -n "$CARGO_REGISTRY" ]; then \
         printf '[source.crates-io]\nreplace-with = "mirror"\n[source.mirror]\nregistry = "%s"\n' \
           "$CARGO_REGISTRY" > /root/.cargo/config.toml; \
       fi
RUN pip install --no-cache-dir "maturin>=1.9,<2"
WORKDIR /src
COPY Cargo.toml Cargo.lock pyproject.toml ./
COPY crates crates
COPY python python
# The cache mounts keep compiled dependencies between image builds.
RUN --mount=type=cache,target=/src/target \
    --mount=type=cache,target=/root/.cargo/registry \
    maturin build --release --out /wheels

FROM ${PYTHON_IMAGE}
ARG PIP_INDEX_URL=https://pypi.org/simple
# The default package needs a recent NVIDIA driver. For an older driver pick a
# build for an earlier CUDA, for example
#   --build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cu126
ARG TORCH_INDEX_URL=
RUN pip install --no-cache-dir "numpy>=2.1" "typing-extensions>=4.10" \
    && pip install --no-cache-dir ${TORCH_INDEX_URL:+--index-url "$TORCH_INDEX_URL"} "torch>=2.4"
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -r /wheels
WORKDIR /work
COPY data data
COPY decks decks
COPY scripts scripts
COPY docs/CARD_API.md docs/CARD_API.md
COPY python/tests python/tests
# Datasets and results live on the host: mount its runs/ directory here.
VOLUME /work/runs
ENV PYTHON=python OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 PYTHONUNBUFFERED=1
CMD ["bash"]
