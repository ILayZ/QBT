# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
FROM rust:1-bookworm@sha256:e8e9a26557403bec5a37ba8b0c3f57ec0992f984ade7dee820071ab418a86b85 AS chef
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

FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c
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
