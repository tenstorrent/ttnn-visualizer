#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

# Runs Tenstorrent IT's shared Cycode scan (secrets, plus SCA/IaC when relevant
# files are staged) from the Husky pre-commit hook.
#
# Opt-in: the hook scan only runs once you have set it up, meaning
# CYCODE_PRECOMMIT_URL is set, the wrapper has been cached before, or
# CYCODE_USE_DOCKER=1 is set. Everyone else's commits go through untouched. If
# you are set up but the `cycode` CLI can't be found, the commit goes through
# with a warning that it was not scanned.
#
# Setup (Tenstorrent staff, on VPN for the first download):
#   export CYCODE_PRECOMMIT_URL=<cycode-precommit repository URL from the guide>
#   brew install cycode && pnpm cycode:auth
# Keep the export in your shell profile, or put CYCODE_PRECOMMIT_URL=... in the
# git-ignored .env at the repo root; the environment wins. It is only used when
# the wrapper isn't cached yet, and stays out of this public repo because the
# host is internal.
# Docker-only (no CLI): export CYCODE_USE_DOCKER=1. Include SAST: --full or
# CYCODE_SCAN_SAST=1. Upstream messages that say `make cycode-auth` mean
# `pnpm cycode:auth` here.
#
# The upstream wrapper lives on internal GitLab and is pinned here by tag and
# SHA-256, then cached under ~/.cache/tt-cycode-precommit/<version>/.
# Emergency bypass for one commit: CYCODE_SKIP_PRECOMMIT=1 git commit ...
#
# Docker mode runs the Cycode CLI image with this repo and ~/.cycode mounted, so
# the image is pinned by digest too; CYCODE_DOCKER_IMAGE still overrides it,
# with a warning.
#
# Upgrading: bump VERSION and SHA256 together after reviewing the new script, and
# DOCKER_IMAGE to the digest of the CLI release you have checked.
# Guide: https://tenstorrent.atlassian.net/wiki/spaces/IT/pages/3180692254

set -euo pipefail

VERSION="v1.0.1"
SHA256="ee6b72bb67a623fe6fdfae0a6a8df5c45f5f9d9ef4344baf4ebd98a233fe22f2"
DOCKER_IMAGE="cycodehq/cycode_cli:v3.28.3@sha256:80b890d4db4d1c6dfef6430dd1cf4dc2ac260406beade70e2c157d0eb6383e6c"

CACHE_ROOT="${XDG_CACHE_HOME:-${HOME:-}/.cache}/tt-cycode-precommit"
CACHE_DIR="${CACHE_ROOT}/${VERSION}"
SCRIPT_PATH="${CACHE_DIR}/cycode-precommit.sh"

# Reads the one variable rather than sourcing the file: .env is not shell, and
# sourcing would run whatever it contains on every commit.
url_from_env_file() {
    local file="$1" line value=""
    [ -f "${file}" ] || return 0
    while IFS= read -r line || [ -n "${line}" ]; do
        line="${line%$'\r'}"
        line="${line#export }"
        case "${line}" in
            CYCODE_PRECOMMIT_URL=*) value="${line#CYCODE_PRECOMMIT_URL=}" ;;
        esac
    done <"${file}"
    value="${value#[\"\']}"
    value="${value%[\"\']}"
    printf '%s' "${value}"
}

if [ -z "${CYCODE_PRECOMMIT_URL:-}" ]; then
    REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    CYCODE_PRECOMMIT_URL="$(url_from_env_file "${REPO_ROOT}/.env")"
fi

# Hook mode (no arguments) is opt-in and honours the bypass before any download,
# so the bypass still works off VPN. Explicit modes such as --auth-only always run.
if [ $# -eq 0 ]; then
    if [ "${CYCODE_SKIP_PRECOMMIT:-0}" = "1" ]; then
        printf '[cycode] WARNING: CYCODE_SKIP_PRECOMMIT=1 is set; skipping the Cycode scan.\n' >&2
        printf '[cycode] Never bypass to commit a real secret; rotate any credential that leaks.\n' >&2
        exit 0
    fi

    # Having the CLI on PATH isn't the opt-in: people install it for other
    # repos, and hooks run from an IDE often can't see Homebrew's bin directory.
    SET_UP=0
    if [ -n "${CYCODE_PRECOMMIT_URL:-}" ] || [ -d "${CACHE_ROOT}" ] || [ "${CYCODE_USE_DOCKER:-0}" = "1" ]; then
        SET_UP=1
    fi
    HAS_CLI=0
    if command -v cycode >/dev/null 2>&1; then
        HAS_CLI=1
    fi

    if [ "${SET_UP}" = "0" ]; then
        if [ "${HAS_CLI}" = "1" ]; then
            printf '[cycode] Cycode scan skipped: CYCODE_PRECOMMIT_URL is not set (staff: see scripts/cycode-precommit.sh).\n' >&2
        fi
        exit 0
    fi
    if [ "${HAS_CLI}" = "0" ] && [ "${CYCODE_USE_DOCKER:-0}" != "1" ]; then
        printf '[cycode] WARNING: this commit was NOT scanned: the cycode CLI is not on PATH.\n' >&2
        printf '[cycode] Fix the PATH your git client uses, or set CYCODE_USE_DOCKER=1.\n' >&2
        exit 0
    fi
fi

die() {
    printf '[cycode] ERROR: %s\n' "$1" >&2
    printf '[cycode] Bypass this commit only with: CYCODE_SKIP_PRECOMMIT=1 git commit ...\n' >&2
    exit 1
}

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

if [ ! -x "${SCRIPT_PATH}" ] || [ "$(sha256_of "${SCRIPT_PATH}")" != "${SHA256}" ]; then
    if [ -z "${CYCODE_PRECOMMIT_URL:-}" ]; then
        die "set CYCODE_PRECOMMIT_URL, in your shell or the repo's .env, to the cycode-precommit repository URL (see the setup notes in scripts/cycode-precommit.sh)."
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
if [ "${CYCODE_DOCKER_IMAGE}" != "${DOCKER_IMAGE}" ]; then
    printf '[cycode] WARNING: CYCODE_DOCKER_IMAGE overrides the pinned image with %s\n' "${CYCODE_DOCKER_IMAGE}" >&2
    case "${CYCODE_DOCKER_IMAGE}" in
        *@sha256:*) ;;
        *) printf '[cycode] WARNING: that image is not pinned by digest.\n' >&2 ;;
    esac
fi
exec "${SCRIPT_PATH}" "${@:---staged}"
