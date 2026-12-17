#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

# Runs Tenstorrent IT's shared Cycode scan (secrets, plus SCA/IaC when relevant
# files are staged) from the Husky pre-commit hook.
#
# Opt-in: the hook scan only runs once you have set it up, meaning
# CYCODE_PRECOMMIT_URL is set, a verified wrapper has been cached before, or
# CYCODE_USE_DOCKER=1 is set. Everyone else's commits go through untouched. If
# you are set up but the `cycode` CLI can't be found, the commit goes through
# with a warning that it was not scanned.
# To stop the scan again: unset CYCODE_PRECOMMIT_URL and CYCODE_USE_DOCKER, and
# delete ~/.cache/tt-cycode-precommit.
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
# sourcing would run whatever it contains on every commit. Accepts what dotenv
# parsers do: leading whitespace, `export`, spaces round `=`, quotes, and a
# trailing ` # comment` on an unquoted value. The last assignment wins.
# The trims are inline expansions, not a helper called through $(...): this runs
# on every commit, and a subshell per .env line would cost a fork each.
url_from_env_file() {
    local file="$1" line value=""
    [ -f "${file}" ] || return 0
    while IFS= read -r line || [ -n "${line}" ]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        case "${line}" in
            export[[:space:]]*)
                line="${line#export}"
                line="${line#"${line%%[![:space:]]*}"}"
                ;;
        esac
        case "${line}" in
            CYCODE_PRECOMMIT_URL*) line="${line#CYCODE_PRECOMMIT_URL}" ;;
            *) continue ;;
        esac
        line="${line#"${line%%[![:space:]]*}"}"
        case "${line}" in
            =*) value="${line#=}" ;;
            *) continue ;;
        esac
        value="${value#"${value%%[![:space:]]*}"}"
        case "${value}" in
            \"*)
                value="${value#\"}"
                value="${value%%\"*}"
                ;;
            \'*)
                value="${value#\'}"
                value="${value%%\'*}"
                ;;
            *)
                value="${value%%[[:space:]]#*}"
                value="${value%"${value##*[![:space:]]}"}"
                ;;
        esac
    done <"${file}"
    printf '%s' "${value}"
}

CYCODE_PRECOMMIT_URL="${CYCODE_PRECOMMIT_URL:-}"
if [ -z "${CYCODE_PRECOMMIT_URL}" ]; then
    REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    CYCODE_PRECOMMIT_URL="$(url_from_env_file "${REPO_ROOT}/.env")"
fi

# Hook mode (no arguments) is opt-in and honours the bypass before any download,
# so the bypass still works off VPN. Explicit modes such as --auth-only always run.
HOOK_MODE=0
if [ $# -eq 0 ]; then
    HOOK_MODE=1
fi

# An empty version directory doesn't count: only a wrapper that was downloaded
# and verified shows that someone finished setting up.
has_cached_wrapper() {
    local candidate
    for candidate in "${CACHE_ROOT}"/*/cycode-precommit.sh; do
        if [ -f "${candidate}" ]; then
            return 0
        fi
    done
    return 1
}

if [ "${HOOK_MODE}" = "1" ]; then
    if [ "${CYCODE_SKIP_PRECOMMIT:-0}" = "1" ]; then
        printf '[cycode] WARNING: CYCODE_SKIP_PRECOMMIT=1 is set; skipping the Cycode scan.\n' >&2
        printf '[cycode] Never bypass to commit a real secret; rotate any credential that leaks.\n' >&2
        exit 0
    fi

    # Having the CLI on PATH isn't the opt-in: people install it for other
    # repos, and hooks run from an IDE often can't see Homebrew's bin directory.
    SET_UP=0
    if [ -n "${CYCODE_PRECOMMIT_URL}" ] || [ "${CYCODE_USE_DOCKER:-0}" = "1" ] || has_cached_wrapper; then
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
    # The bypass only exists in hook mode, so don't offer it to `pnpm cycode:*`.
    if [ "${HOOK_MODE}" = "1" ]; then
        printf '[cycode] Bypass this commit only with: CYCODE_SKIP_PRECOMMIT=1 git commit ...\n' >&2
    fi
    exit 1
}

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

# The wrapper is checked and run from a private directory, never from the cache
# path: a file checked in place could be swapped before it runs if the cache
# directory is somewhere other users can write (XDG_CACHE_HOME can point there).
RUN_DIR="$(mktemp -d "${TMPDIR:-/tmp}/tt-cycode-precommit.XXXXXX")"
trap 'rm -rf "${RUN_DIR}"' EXIT
RUN_COPY="${RUN_DIR}/cycode-precommit.sh"

if [ -f "${SCRIPT_PATH}" ]; then
    cp "${SCRIPT_PATH}" "${RUN_COPY}"
fi

if [ ! -f "${RUN_COPY}" ] || [ "$(sha256_of "${RUN_COPY}")" != "${SHA256}" ]; then
    if [ -z "${CYCODE_PRECOMMIT_URL}" ]; then
        die "set CYCODE_PRECOMMIT_URL, in your shell or the repo's .env, to the cycode-precommit repository URL (see the setup notes in scripts/cycode-precommit.sh)."
    fi
    # A value that isn't an https URL could be read by curl as an option, or
    # send the request in clear text. Don't echo it: the host is internal.
    case "${CYCODE_PRECOMMIT_URL}" in
        https://*) ;;
        *) die "CYCODE_PRECOMMIT_URL must be an https:// URL." ;;
    esac
    if ! curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 5 --max-time 30 \
        "${CYCODE_PRECOMMIT_URL%/}/-/raw/${VERSION}/bin/cycode-precommit.sh" -o "${RUN_COPY}"; then
        die "could not download cycode-precommit ${VERSION} (VPN needed once)."
    fi
    if [ "$(sha256_of "${RUN_COPY}")" != "${SHA256}" ]; then
        die "cycode-precommit ${VERSION} checksum mismatch; refusing to run it."
    fi
    # Cache only what has been verified, so a failed download leaves nothing
    # behind that looks like a finished setup. Losing the cache isn't fatal.
    if ! { mkdir -p "${CACHE_DIR}" && chmod 700 "${CACHE_DIR}" &&
        cp "${RUN_COPY}" "${SCRIPT_PATH}.new" && mv "${SCRIPT_PATH}.new" "${SCRIPT_PATH}"; } 2>/dev/null; then
        printf '[cycode] WARNING: could not cache the wrapper in %s; it will be downloaded again next time.\n' "${CACHE_DIR}" >&2
    fi
fi
chmod 700 "${RUN_COPY}"

export CYCODE_DOCKER_IMAGE="${CYCODE_DOCKER_IMAGE:-${DOCKER_IMAGE}}"
if [ "${CYCODE_DOCKER_IMAGE}" != "${DOCKER_IMAGE}" ]; then
    printf '[cycode] WARNING: CYCODE_DOCKER_IMAGE overrides the pinned image with %s\n' "${CYCODE_DOCKER_IMAGE}" >&2
    case "${CYCODE_DOCKER_IMAGE}" in
        *@sha256:*) ;;
        *) printf '[cycode] WARNING: that image is not pinned by digest.\n' >&2 ;;
    esac
fi

# Not exec: the private copy has to be removed once the wrapper finishes.
STATUS=0
"${RUN_COPY}" "${@:---staged}" || STATUS=$?
exit "${STATUS}"
