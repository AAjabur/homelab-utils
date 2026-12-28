ARG FLUX_VERSION=v2.10.2
FROM ghcr.io/fluxcd/flux-cli:${FLUX_VERSION} AS flux

FROM alpine:3
RUN apk add --no-cache age ca-certificates git github-cli kubectl python3 py3-pip sops \
    && pip install --no-cache-dir --break-system-packages --root-user-action=ignore pykeepass==4.2.0
COPY --from=flux /usr/local/bin/flux /usr/local/bin/flux
ENV PYTHONUNBUFFERED=1 \
    EDITOR=vi \
    GH_CONFIG_DIR=/dev/shm/gh \
    GH_NO_UPDATE_NOTIFIER=1 \
    KUBECONFIG=/cluster/generated/kubeconfig
COPY bootstrap.py /app/
COPY template /app/template
WORKDIR /cluster
ENTRYPOINT ["python3", "/app/bootstrap.py"]
