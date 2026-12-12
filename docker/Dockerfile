FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update -y && \
    apt-get install -y --no-install-recommends \
      git curl jq ca-certificates build-essential sudo python3 bzip2 unzip && \
    rm -rf /var/lib/apt/lists/*

# Match EC2 AMI directory layout (/opt/circulex owned by ubuntu:ubuntu)
RUN mkdir -p /opt/circulex/circulex-agent-runtime /opt/circulex/workspace && \
    chown -R ubuntu:ubuntu /opt/circulex

USER ubuntu
ENV HOME=/home/ubuntu
ENV PATH="/home/ubuntu/.local/share/mise/shims:/home/ubuntu/.local/bin:/usr/local/bin:/usr/bin:/bin"
ENV UV_PROJECT_ENVIRONMENT=/opt/circulex/.venv

WORKDIR /home/ubuntu

# Install exact AMI toolchain from circulex-backend/infra/packer/sandbox.pkr.hcl
RUN curl -LsSf https://astral.sh/uv/install.sh | sh && \
    curl -fsSL https://mise.run | sh && \
    curl -fsSL https://raw.githubusercontent.com/strands-agents/box/main/install.sh | sh && \
    curl -fsSL https://github.com/block/goose/releases/latest/download/download_cli.sh | CONFIGURE=false bash && \
    uv python install 3.12

WORKDIR /opt/circulex/circulex-agent-runtime
COPY --chown=ubuntu:ubuntu pyproject.toml uv.lock README.md ./
COPY --chown=ubuntu:ubuntu src ./src
RUN uv sync --frozen && \
    mkdir -p /opt/circulex/state /opt/circulex/reports /opt/circulex/circulars /home/ubuntu/.strands/box
