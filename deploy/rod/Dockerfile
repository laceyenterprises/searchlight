ARG PYTHON_IMAGE=python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
FROM ${PYTHON_IMAGE} AS builder

WORKDIR /build
COPY pyproject.toml setup.py README.md LICENSE NOTICE ./
COPY lib/python/ lib/python/
COPY catalogs/ catalogs/
COPY config/ config/
COPY fixtures/ fixtures/
COPY tasks/ tasks/
COPY schemas/work-unit/v1/ schemas/work-unit/v1/
COPY tests/fixtures/work-unit/v1/ tests/fixtures/work-unit/v1/
RUN python -m pip install --no-cache-dir --prefix=/install '.[pdf]'

FROM ${PYTHON_IMAGE}
COPY --from=builder /install/ /usr/local/
RUN install -d -m 0700 -o 10001 -g 10001 /var/lib/research-desk

WORKDIR /var/lib/research-desk
ENV SEW_MODE=standalone \
    SEW_STATE_ROOT=/var/lib/research-desk \
    PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
STOPSIGNAL SIGINT
ENTRYPOINT ["sew", "rod", "serve", "--profile", "public"]
