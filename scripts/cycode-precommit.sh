#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

# Runs Tenstorrent IT's shared Cycode scan (secrets, plus SCA/IaC when relevant
# files are staged) from the Husky pre-commit hook.
#
# Opt-in: the hook scan only runs when the `cycode` CLI is on PATH, or when
# CYCODE_USE_DOCKER=1 is set. Contributors without Cycode access are untouched.
#
# Setup (Tenstorrent staff, on VPN for the first download):
#   export CYCODE_PRECOMMIT_URL=<cycode-precommit repository URL from the guide>
#   brew install cycode && pnpm cycode:auth
# Keep the export in your shell profile. It is only read when the wrapper isn't
# cached yet, and stays out of this public repo because the host is internal.
# Docker-only (no CLI): export CYCODE_USE_DOCKER=1. Include SAST: --full or
# CYCODE_SCAN_SAST=1. Upstream messages that say `make cycode-auth` mean
# `pnpm cycode:auth` here.
#
# The upstream wrapper lives on internal GitLab and is pinned here by tag and
# SHA-256, then cached under ~/.cache/tt-cycode-precommit/<version>/.
# Emergency bypass for one commit: CYCODE_SKIP_PRECOMMIT=1 git commit ...
#
# Docker mode runs the Cycode CLI image with this repo and ~/.cycode mounted, so
# the image is pinned by digest too; CYCODE_DOCKER_IMAGE still overrides it.
#
# Upgrading: bump VERSION and SHA256 together after reviewing the new script, and
# DOCKER_IMAGE to the digest of the CLI release you have checked.
# Guide: https://tenstorrent.atlassian.net/wiki/spaces/IT/pages/3180692254

set -euo pipefail

VERSION="v1.0.1"
SHA256="ee6b72bb67a623fe6fdfae0a6a8df5c45f5f9d9ef4344baf4ebd98a233fe22f2"
DOCKER_IMAGE="cycodehq/cycode_cli:v3.28.3@sha256:80b890d4db4d1c6dfef6430dd1cf4dc2ac260406beade70e2c157d0eb6383e6c"

# Hook mode (no arguments) is opt-in and honours the bypass before any download,
# so the bypass still works off VPN. Explicit modes such as --auth-only always run.
if [ $# -eq 0 ]; then
    if [ "${CYCODE_SKIP_PRECOMMIT:-0}" = "1" ]; then
        printf '[cycode] WARNING: CYCODE_SKIP_PRECOMMIT=1 is set; skipping the Cycode scan.\n' >&2
        printf '[cycode] Never bypass to commit a real secret; rotate any credential that leaks.\n' >&2
        exit 0
    fi
    if ! command -v cycode >/dev/null 2>&1 && [ "${CYCODE_USE_DOCKER:-0}" != "1" ]; then
        exit 0
    fi
fi

die() {
    printf '[cycode] ERROR: %s\n' "$1" >&2
    printf '[cycode] Bypass this commit only with: CYCODE_SKIP_PRECOMMIT=1 git commit ...\n' >&2
    exit 1
}

CACHE_DIR="${XDG_CACHE_HOME:-${HOME}/.cache}/tt-cycode-precommit/${VERSION}"
SCRIPT_PATH="${CACHE_DIR}/cycode-precommit.sh"

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

if [ ! -x "${SCRIPT_PATH}" ] || [ "$(sha256_of "${SCRIPT_PATH}")" != "${SHA256}" ]; then
    if [ -z "${CYCODE_PRECOMMIT_URL:-}" ]; then
        die "set CYCODE_PRECOMMIT_URL to the cycode-precommit repository URL (see the setup notes in scripts/cycode-precommit.sh)."
    fi
    mkdir -p "${CACHE_DIR}"
    TMP_FILE="$(mktemp "${CACHE_DIR}/cycode-precommit.XXXXXX")"
    trap 'rm -f "${TMP_FILE}"' EXIT
    if ! curl -fsSL --connect-timeout 5 --max-time 30 \
        "${CYCODE_PRECOMMIT_URL%/}/-/raw/${VERSION}/bin/cycode-precommit.sh" -o "${TMP_FILE}"; then
        die "could not download cycode-precommit ${VERSION} (VPN needed once)."
    fi
    if [ "$(sha256_of "${TMP_FILE}")" != "${SHA256}" ]; then
        die "cycode-precommit ${VERSION} checksum mismatch; refusing to run it."
    fi
    chmod +x "${TMP_FILE}"
    mv "${TMP_FILE}" "${SCRIPT_PATH}"
    trap - EXIT
fi

export CYCODE_DOCKER_IMAGE="${CYCODE_DOCKER_IMAGE:-${DOCKER_IMAGE}}"
exec "${SCRIPT_PATH}" "${@:---staged}"
