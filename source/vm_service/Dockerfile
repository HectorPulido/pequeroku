FROM --platform=$BUILDPLATFORM python:3.13-slim

ARG TARGETARCH
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBUG=0

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      build-essential gcc libc6-dev libffi-dev libssl-dev libpq-dev \
      qemu-utils cloud-image-utils genisoimage openssh-client \
      curl ca-certificates iproute2 iptables netcat-traditional && \
    case "$TARGETARCH" in \
      amd64) \
        apt-get install -y --no-install-recommends qemu-system-x86 ovmf \
        ;; \
      arm64) \
        apt-get install -y --no-install-recommends qemu-system-arm qemu-efi-aarch64 ipxe-qemu qemu-system-data \
        ;; \
      *) echo "Unsupported TARGETARCH: $TARGETARCH" && exit 1 ;; \
    esac && \
    rm -rf /var/lib/apt/lists/* \
    && pip install --upgrade pip \
    && pip install poetry

WORKDIR /app

COPY pyproject.toml poetry.lock* ./

RUN poetry config virtualenvs.create false \
 && poetry install --no-root --no-interaction --no-ansi

COPY . .
# Keep source immutable to guests. Even a checkout made with umask 077 must
# allow the per-VM UID to traverse to and read the SSH ownership helper.
RUN command -v setpriv && chmod -R go-w /app \
 && chmod 0711 /app /app/qemu_manager \
 && chmod 0644 /app/qemu_manager/ssh_peer.py
