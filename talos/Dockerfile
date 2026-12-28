FROM alpine:3
RUN apk add --no-cache ca-certificates kubectl python3 py3-pip py3-jinja2 \
    && pip install --no-cache-dir --break-system-packages --root-user-action=ignore pykeepass==4.2.0

# Última versão estável do Talos. O ADD confere a cada build se saiu uma nova.
# Para fixar uma versão: --build-arg TALOS_RELEASE=download/v1.15.0
ARG TALOS_RELEASE=latest/download
ARG TARGETARCH
ADD https://github.com/siderolabs/talos/releases/${TALOS_RELEASE}/sha256sum.txt /tmp/talos/
ADD https://github.com/siderolabs/talos/releases/${TALOS_RELEASE}/talosctl-linux-${TARGETARCH} /tmp/talos/
RUN cd /tmp/talos \
    && grep " talosctl-linux-${TARGETARCH}\$" sha256sum.txt | sha256sum -c - \
    && install -m 0755 "talosctl-linux-${TARGETARCH}" /usr/local/bin/talosctl \
    && rm -r /tmp/talos

# Topf: muda a configuração de máquinas já instaladas. Precisa acompanhar a versão do Talos
ARG TOPF_VERSION=v0.7.0
ADD https://github.com/postfinance/topf/releases/download/${TOPF_VERSION}/topf_linux_${TARGETARCH}.tar.gz /tmp/topf/topf.tar.gz
COPY topf.sha256 /tmp/topf/
RUN cd /tmp/topf \
    && echo "$(grep " ${TOPF_VERSION} ${TARGETARCH}\$" topf.sha256 | cut -d' ' -f1)  topf.tar.gz" | sha256sum -c - \
    && tar -xzf topf.tar.gz topf \
    && install -m 0755 topf /usr/local/bin/topf \
    && rm -r /tmp/topf

ENV PYTHONUNBUFFERED=1 \
    TALOSCONFIG=/cluster/generated/talosconfig \
    KUBECONFIG=/cluster/generated/kubeconfig
COPY install.py topf-segredos /app/
COPY templates /app/templates
ENTRYPOINT ["python3", "/app/install.py"]
