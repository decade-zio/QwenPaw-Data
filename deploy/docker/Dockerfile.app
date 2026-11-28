# QwenPaw-Data application image.
#
# The application is published on PyPI, so this image installs the released
# wheels instead of building the workspace from source. Every download goes
# through the Aliyun PyPI mirror, and the apt sources point at the Aliyun
# Debian mirror, so the build needs no other registry.
#
# One container runs the whole application:
#
#   auth     — control plane: platform admin, tenants, workspaces, RBAC
#   context  — DataBridge API, semantic layer, graph memory, MCP endpoint
#   host     — conversation runtime, agent orchestration, sessions, artifacts
#   console  — the browser portal (chat UI + DataBridge UI)
#   nginx    — the public entrypoint
#
# The Console refuses any non-loopback upstream and rejects any peer that is
# not on the loopback interface. Running it next to the other services in one
# container keeps every internal hop on loopback and keeps the service
# credentials on the server.
ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}

ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_TRUSTED_HOST=mirrors.aliyun.com
ARG APT_MIRROR=mirrors.aliyun.com
# The release that all services pin.
ARG PACKAGE_VERSION=0.4.1

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST} \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QWENPAW_DATA_PACKAGE_VERSION=${PACKAGE_VERSION}

# Switching the sources before apt-get update keeps the index download on the
# mirror.
RUN set -eux; \
    if [ -n "${APT_MIRROR}" ]; then \
        sed -i "s|deb.debian.org|${APT_MIRROR}|g; s|security.debian.org|${APT_MIRROR}|g" \
            /etc/apt/sources.list 2>/dev/null || true; \
        sed -i "s|deb.debian.org|${APT_MIRROR}|g; s|security.debian.org|${APT_MIRROR}|g" \
            /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl git build-essential nginx-light wget; \
    rm -rf /var/lib/apt/lists/*

ENV VIRTUAL_ENV=/opt/qwenpaw-data/.venv
ENV PATH="/opt/qwenpaw-data/.venv/bin:${PATH}"

RUN python3 -m venv "${VIRTUAL_ENV}"

# The Docker CLI lets the provisioner start one Neo4j instance per workspace
# against the host daemon (the socket is mounted at run time). Only the client
# is installed: the daemon stays on the host. The static build comes from the
# Aliyun Docker CE mirror, so no other registry is involved.
#
# An explicit version is required: the Debian `docker.io` package is 20.10,
# whose API level (1.41) is below the minimum a modern daemon accepts (1.44).
ARG DOCKER_CLI_VERSION=29.2.1
ARG DOCKER_CLI_ARCH=x86_64
RUN set -eux; \
    curl -fsSL \
        "https://mirrors.aliyun.com/docker-ce/linux/static/stable/${DOCKER_CLI_ARCH}/docker-${DOCKER_CLI_VERSION}.tgz" \
        -o /tmp/docker-cli.tgz; \
    tar -xzf /tmp/docker-cli.tgz -C /tmp docker/docker; \
    install -m 0755 /tmp/docker/docker /usr/local/bin/docker; \
    rm -rf /tmp/docker-cli.tgz /tmp/docker; \
    docker --version

# The released wheels carry the browser applications for the Console, so no
# Node.js build is needed at image build time.
#
# The analysis stack is installed in the same virtualenv because the `local`
# workspace backend runs the agent inside this process: pandas, numpy,
# matplotlib and openpyxl must be importable by the agent's own code.
RUN set -eux; \
    pip install --no-cache-dir \
        --index-url "${PIP_INDEX_URL}" \
        --trusted-host "${PIP_TRUSTED_HOST}" \
        "qwenpaw-data-cli==${PACKAGE_VERSION}" \
        "qwenpaw-data-console==${PACKAGE_VERSION}" \
        "qwenpaw-data-context==${PACKAGE_VERSION}" \
        "qwenpaw-data-auth==${PACKAGE_VERSION}"; \
    pip install --no-cache-dir \
        --index-url "${PIP_INDEX_URL}" \
        --trusted-host "${PIP_TRUSTED_HOST}" \
        pandas numpy matplotlib openpyxl tabulate; \
    pip check; \
    python -c \
        "import qwenpaw_data_auth, qwenpaw_data.context, qwenpaw_data.host.core, qwenpaw_data.console; \
         print('released packages ready')"

COPY deploy/docker/entrypoint.sh /usr/local/bin/qwenpaw-app
COPY deploy/workspace_provisioner.py /usr/local/bin/qwenpaw-provisioner.py
COPY deploy/bootstrap_tenant.py /usr/local/bin/qwenpaw-bootstrap.py
COPY deploy/cleanup_tenant.py /usr/local/bin/qwenpaw-cleanup.py
COPY deploy/graph_instances.py /usr/local/bin/graph_instances.py
COPY deploy/sync_model_config.py /usr/local/bin/qwenpaw-sync-models.py
RUN chmod +x /usr/local/bin/qwenpaw-app \
    && mkdir -p /data/qwenpaw-data/workspaces/.secrets

# The released profiling package ships table-layer adapters for PostgreSQL,
# SQLite and BigQuery only. MySQL and ODPS work everywhere else in the
# stack, but the profiling engine dispatches its metadata layer by
# datasource type and raises KeyError for anything it does not know.
#
# This installs the two missing adapters and their SQL executors into the
# installed package. The script fails the build if the registration does
# not take, so a wheel upgrade that changes the package layout breaks the
# build instead of the runtime.
COPY patches/ /opt/qwenpaw-data/patches/
RUN set -eux; \
    cd /opt/qwenpaw-data/patches; \
    python install_profiling_adapters.py

ENV QWENPAW_DATA_HOME=/data/qwenpaw-data \
    QWENPAW_DATA_CONSOLE_PORT=8767 \
    QWENPAW_DATA_AUTH_PORT=8088 \
    QWENPAW_DATA_CONTEXT_PORT=8765 \
    QWENPAW_DATA_HOST_PORT=8089

VOLUME ["/data/qwenpaw-data"]

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=5s --start-period=40s --retries=15 \
    CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1

ENTRYPOINT ["/usr/local/bin/qwenpaw-app"]
