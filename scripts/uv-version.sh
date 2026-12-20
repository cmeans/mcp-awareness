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

# Print the uv version this project uses: the tag of the Dockerfile's
# `FROM ghcr.io/astral-sh/uv:<version> AS uv` line, which Dependabot updates.
# CI (setup-uv) and scripts/holodeck/install-locked.sh read it from here, so
# the image, CI and the holodeck deploy use the same uv.
#
# Usage: uv-version.sh [repo-dir]     (default: this script's repo)
set -euo pipefail

REPO_DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

version=$(sed -nE 's|^FROM ghcr\.io/astral-sh/uv:([0-9]+\.[0-9]+\.[0-9]+)( .*)?$|\1|p' "${REPO_DIR}/Dockerfile")
if [[ -z "$version" || "$version" == *$'\n'* ]]; then
    echo "uv-version.sh: expected one 'FROM ghcr.io/astral-sh/uv:<x.y.z> AS uv' line in ${REPO_DIR}/Dockerfile" >&2
    exit 1
fi
echo "$version"
