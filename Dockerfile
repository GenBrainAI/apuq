# Build native dependencies for Distroless Debian 12's Python 3.11.
FROM python:3.11-slim-bookworm@sha256:f06d01d4ba3f8ad5af45a3ec87df19c1d317d8e8961edc0fabda61811af6f7cf AS builder
ENV PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /src
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY apuq ./apuq
RUN pip install --only-binary=:all: --target /opt/apuq '.[http]' \
    && mkdir -p /runtime/data /runtime/etc/apuq

FROM gcr.io/distroless/python3-debian12@sha256:2fdb05402a2cf21cf78fdb3ba4c5db167241e9e498140f5bf689d7efb773731f
ENV PYTHONPATH=/opt/apuq PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=builder /opt/apuq /opt/apuq
# Only /data belongs to the app uid. /etc/apuq (the token mount point) and every system path stay
# root-owned; tools/check-image.py and the M5 check refuse a --chown anywhere else.
COPY --from=builder /runtime/etc/apuq /etc/apuq
COPY --from=builder --chown=10001:10001 /runtime/data /data
USER 10001
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8080
ENTRYPOINT ["/usr/bin/python3.11", "-m", "apuq"]
CMD ["serve", "--db", "/data/apuq.db", "--tokens", "/etc/apuq/tokens.json", "--host", "0.0.0.0", "--port", "8080"]
