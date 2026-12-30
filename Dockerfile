# mcp-awareness — ambient system awareness for AI agents
# Copyright (C) 2026 Chris Means
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

# uv, at the version used everywhere: this image, CI (setup-uv) and the holodeck deploy
# (scripts/holodeck/install-locked.sh) all read it from this tag, through
# scripts/uv-version.sh. Dependabot updates it.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

# Build the wheel with the hatchling version in uv.lock (the `build` group), without build
# isolation, so a new hatchling release can't change or break the build (#432). Only the
# wheel leaves this stage.
FROM python:3.13-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
COPY scripts/fetch-page.py scripts/page.json scripts/
RUN python scripts/fetch-page.py
RUN uv export --locked --only-group build --no-emit-project \
        | uv pip install --no-config --system --no-cache --require-hashes -r - \
    && uv build --wheel --no-build-isolation --python /usr/local/bin/python --out-dir /dist

FROM python:3.13-slim

LABEL org.opencontainers.image.title="mcp-awareness"
LABEL org.opencontainers.image.description="MCP server for ambient system awareness"
LABEL org.opencontainers.image.source="https://github.com/cmeans/mcp-awareness"
LABEL org.opencontainers.image.url="https://github.com/cmeans/mcp-awareness"
LABEL org.opencontainers.image.documentation="https://github.com/cmeans/mcp-awareness/blob/main/docs/deployment-guide.md"
LABEL org.opencontainers.image.licenses="AGPL-3.0-or-later"
LABEL org.opencontainers.image.authors="Chris Means"
LABEL org.opencontainers.image.vendor="Chris Means"

WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
COPY alembic.ini ./
COPY alembic/ alembic/
COPY docker-entrypoint.sh ./
COPY seed-demo.sql seed_demo.py ./

# pipefail makes the build fail if uv export fails, instead of installing nothing from it.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# The runtime dependencies come from uv.lock, with the hashes it records, so the image runs
# the versions CI tested and a rebuild of the same commit installs the same versions.
# --locked fails the build if uv.lock is out of date with pyproject.toml instead of
# re-resolving. The project is installed from the wheel built above, with --no-deps, so
# nothing is resolved or downloaded outside uv.lock. --no-config keeps `uv pip` from
# reading [tool.uv] in pyproject.toml: its constraint-dependencies would be added as
# requirements without hashes, which --require-hashes rejects. uv.lock already applies them.
# pip is removed because the app is installed with uv, and the packages bundled in pip fail
# the image scan. ensurepip holds a second copy of pip, which the scan doesn't report.
# --compile-bytecode: the server's user can't write compiled files, and each schema check
# starts a new Python process, which would compile its modules again. compileall does the
# same for Python's own library.
RUN --mount=type=bind,from=build,source=/dist,target=/tmp/dist \
    uv export --locked --no-dev --no-emit-project \
        | uv pip install --no-config --system --no-cache --compile-bytecode --require-hashes -r - \
    && uv pip install --no-config --system --no-cache --compile-bytecode --no-deps /tmp/dist/*.whl \
    && python -m pip uninstall --yes --root-user-action=ignore pip \
    && rm -r "$(python -c 'import ensurepip; print(ensurepip.__path__[0])')" \
    && python -m compileall -q -x 'site-packages|/test/' "$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')" \
    && useradd --system --no-create-home awareness \
    && mkdir -p /app/data \
    && chown -R awareness:awareness /app

ENV AWARENESS_TRANSPORT=streamable-http
ENV AWARENESS_HOST=0.0.0.0
ENV AWARENESS_PORT=8420

EXPOSE 8420

USER awareness

ENTRYPOINT ["./docker-entrypoint.sh"]
