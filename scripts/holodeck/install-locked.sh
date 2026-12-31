#!/usr/bin/env bash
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

# Install mcp-awareness into an app node's venv with the dependency versions
# pinned in uv.lock, the same versions CI tests and the Docker image ships.
# Runs on the app node, from the checkout it installs, as the user that owns
# the venv. The deploy playbook in cmeans/mcp-awareness-infra and create-app-ct.sh
# call it once the checkout is at the version to deploy, so the lockfile and this
# script always come from the commit being deployed.
#
# Usage: install-locked.sh [app-dir]     (default: /opt/mcp-awareness)
#
# The nodes have only pip, so uv is installed into the app's venv first, at the
# version scripts/uv-version.sh reads from the Dockerfile. Then `uv sync` makes
# the venv match uv.lock exactly: it installs the locked runtime dependencies,
# removes packages the lock no longer has, and installs the project editable.
# --locked stops the install if uv.lock is out of date with pyproject.toml.
#
# The project is built with the hatchling version in uv.lock (the `build`
# group), without build isolation, so nothing outside the lock is resolved. The
# first sync installs the dependencies and hatchling; the second builds the
# project with them. Once a commit's locked versions are installed, a re-run
# needs no network.
set -euo pipefail

APP_DIR="${1:-/opt/mcp-awareness}"
VENV="${APP_DIR}/venv"

# uv syncs into the existing venv instead of creating .venv in the checkout.
export UV_PROJECT_ENVIRONMENT="$VENV"
# No uv cache: `sudo -u` may leave HOME pointing at a directory this user can't
# write, and packages already at their locked version aren't downloaded anyway.
export UV_NO_CACHE=1

cd "$APP_DIR"

UV_VERSION="$(scripts/uv-version.sh "$APP_DIR")"
"${VENV}/bin/python" -m pip install --quiet --disable-pip-version-check "uv==${UV_VERSION}"

SYNC=("${VENV}/bin/uv" sync --locked --no-dev --group build --quiet)
"${SYNC[@]}" --no-install-project
"${SYNC[@]}" --no-build-isolation-package mcp-awareness-server

# The site's page, at the version in scripts/page.json. Fetched only when that changes.
# Agents don't need it, so without it the server still gets installed and started.
if ! "${VENV}/bin/python" scripts/fetch-page.py; then
    echo "  WARNING: couldn't get the site's page; the site keeps the one it has, if any." >&2
    echo "  To try again, as root (a page root owns couldn't be updated later):" >&2
    echo "  sudo -u $(id -un) ${VENV}/bin/python ${APP_DIR}/scripts/fetch-page.py && systemctl restart mcp-awareness" >&2
fi
