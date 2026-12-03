# syntax=docker/dockerfile:1
FROM rust:1-bookworm@sha256:49b7b30d7c9511319995d1d5f6ad7a1859588064d6d8cb67dac487c548d71d86 AS chef
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends libfontconfig1-dev && rm -rf /var/lib/apt/lists/*
RUN cargo install cargo-chef --version 0.1.77 --locked

FROM chef AS planner
COPY Cargo.toml Cargo.lock ./
COPY apps/cli/ apps/cli/
COPY crates/qbt-engine/ crates/qbt-engine/
COPY crates/qbt-report/ crates/qbt-report/
RUN cargo chef prepare --recipe-path recipe.json

FROM chef AS build
COPY --from=planner /src/recipe.json recipe.json
# Keep the compiled dependencies in this layer so the CI cache can export them.
RUN CARGO_BUILD_JOBS=2 cargo chef cook --locked --release --package qbt-cli --recipe-path recipe.json
COPY Cargo.toml Cargo.lock ./
COPY apps/cli/ apps/cli/
COPY crates/qbt-engine/ crates/qbt-engine/
COPY crates/qbt-report/ crates/qbt-report/
RUN cargo build --locked --release --package qbt-cli --jobs 2 \
    && install -Dm0555 target/release/qbt /out/qbt

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 QBT_BINARY=/usr/local/bin/qbt
WORKDIR /opt/qbt
RUN apt-get update && apt-get install -y --no-install-recommends libfontconfig1 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
COPY apps/platform/requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY --from=build /out/qbt /usr/local/bin/qbt
COPY apps/platform/ apps/platform/
COPY apps/web/ apps/web/
USER 10001:10001
