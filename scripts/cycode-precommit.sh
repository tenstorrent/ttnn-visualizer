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
# SHA-256, then cached under ~/.cache/tt-cycode-precommit/<version>/, or under
# $XDG_CACHE_HOME if set. A cache that other users can write to is never used:
# the wrapper is downloaded on every run instead, and one found there isn't an
# opt-in.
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

CACHE_BASE="${XDG_CACHE_HOME:-${HOME:-}/.cache}"
CACHE_ROOT="${CACHE_BASE}/tt-cycode-precommit"
CACHE_DIR="${CACHE_ROOT}/${VERSION}"
SCRIPT_PATH="${CACHE_DIR}/cycode-precommit.sh"
CACHE_REFUSED=""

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

# Succeeds when no other user can change the cache: each folder from / down is
# root's or yours and closed to other users' writes, though a sticky one above
# the cache, such as /tmp, may be shared. The cache's own folders must be yours,
# not symlinks, and closed to other users' writes even when sticky. The cache
# paths, CACHE_BASE included, are pinned to the physical path checked, so a
# symlink above can't move them later in the run. On failure CACHE_REFUSED names
# the folder at fault, or is empty if the cache's parent doesn't exist.
cache_is_private() {
    local base dir found=""
    local -a own=() above=()
    CACHE_REFUSED=""
    base="$(cd -P -- "${CACHE_BASE}" 2>/dev/null && pwd -P)" || return 1
    base="${base%/}"
    CACHE_BASE="${base:-/}"
    CACHE_ROOT="${base}/tt-cycode-precommit"
    CACHE_DIR="${CACHE_ROOT}/${VERSION}"
    SCRIPT_PATH="${CACHE_DIR}/cycode-precommit.sh"
    # The version in use is named as well as globbed: a folder that can be
    # searched but not read lists nothing.
    for dir in "${CACHE_ROOT}" "${CACHE_DIR}" "${CACHE_ROOT}"/*/; do
        dir="${dir%/}"
        if [ -L "${dir}" ] || { [ -e "${dir}" ] && [ ! -O "${dir}" ]; }; then
            CACHE_REFUSED="${dir}"
            return 1
        fi
        if [ -e "${dir}" ]; then
            own+=("${dir}")
        fi
    done
    dir="${base}"
    while [ -n "${dir}" ]; do
        above+=("${dir}")
        dir="${dir%/*}"
    done
    above+=(/)
    # find, as test(1) can't see another user's write bit, and stat's flags
    # differ between macOS and Linux. Sticky only helps above the cache: in it,
    # anyone who can write could add a version.
    if [ "${#own[@]}" -gt 0 ]; then
        found="$(find "${own[@]}" -maxdepth 0 \( -perm -0020 -o -perm -0002 \) -print 2>/dev/null)" ||
            found="${CACHE_ROOT}"
    fi
    if [ -z "${found}" ]; then
        found="$(find "${above[@]}" -maxdepth 0 \( ! -user 0 ! -user "${EUID}" -o \
            \( -perm -0020 -o -perm -0002 \) ! -perm -1000 \) -print 2>/dev/null)" || found="${base:-/}"
    fi
    CACHE_REFUSED="${found%%$'\n'*}"
    [ -z "${CACHE_REFUSED}" ]
}

wrapper_in_cache() {
    local candidate
    for candidate in "${CACHE_ROOT}"/*/cycode-precommit.sh; do
        if [ -f "${candidate}" ]; then
            return 0
        fi
    done
    return 1
}

# An empty version directory doesn't count: only a wrapper that was downloaded
# and verified shows that someone finished setting up. Nor does one in a cache
# that other users can change, since any of them could have put it there. The
# first look is a cheap one at the configured path, so commits from people who
# haven't set up cost nothing; the wrapper must still be there once the path is
# checked and pinned.
has_cached_wrapper() {
    wrapper_in_cache && cache_is_private && wrapper_in_cache
}

# Only a folder's owner can close it to other users' writes; anyone else needs
# a cache somewhere else.
cache_fix_hint() {
    if [ -L "${CACHE_REFUSED}" ]; then
        printf '[cycode] To use the cache, replace the symlink %s with a folder.\n' "${CACHE_REFUSED}" >&2
    elif [ -O "${CACHE_REFUSED}" ]; then
        printf "[cycode] To use the cache, run: chmod go-w '%s'\n" "${CACHE_REFUSED}" >&2
    else
        printf '[cycode] To use a cache, point XDG_CACHE_HOME to a folder only you can write to.\n' >&2
    fi
}

warn_cache_refused() {
    printf '[cycode] WARNING: not using the wrapper cache: %s is a symlink or other users can write to it.\n' "${CACHE_REFUSED}" >&2
    cache_fix_hint
    printf '[cycode] Until then, the wrapper is downloaded on every run.\n' >&2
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
        # Set only when a wrapper was found and refused: its owner may have set
        # up through the cache alone, and believes their commits are scanned.
        if [ -n "${CACHE_REFUSED}" ]; then
            printf '[cycode] WARNING: this commit was NOT scanned: ignoring the cached wrapper, as %s is a symlink or other users can write to it.\n' "${CACHE_REFUSED}" >&2
            cache_fix_hint
        fi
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

# The copy is written to a new file with a random name and renamed over the
# wrapper, so nothing already in the cache folder is written through. mv would
# move it into a folder at the wrapper's name rather than replace it, so that is
# refused. New folders are private whatever the umask (mkdir -m sets only the
# last one's mode, hence the subshell), and the cache is checked again once they
# exist, in case another user made one first.
save_wrapper() {
    local tmp=""
    if (umask 077 && mkdir -p "${CACHE_BASE}") && cache_is_private &&
        { [ -e "${CACHE_ROOT}" ] || mkdir -m 700 "${CACHE_ROOT}"; } &&
        { [ -e "${CACHE_DIR}" ] || mkdir -m 700 "${CACHE_DIR}"; } &&
        cache_is_private && [ ! -d "${SCRIPT_PATH}" ] &&
        tmp="$(mktemp "${SCRIPT_PATH}.XXXXXX")" &&
        cp "${RUN_COPY}" "${tmp}" && mv -f "${tmp}" "${SCRIPT_PATH}"; then
        return 0
    fi
    if [ -n "${tmp}" ]; then
        rm -f "${tmp}"
    fi
    return 1
}

# The wrapper is checked and run from a private directory, never from the cache
# path: a file checked in place could be swapped before it runs, and the cache
# check sees owners and mode bits but not ACLs.
RUN_DIR="$(mktemp -d "${TMPDIR:-/tmp}/tt-cycode-precommit.XXXXXX")"
trap 'rm -rf "${RUN_DIR}"' EXIT
RUN_COPY="${RUN_DIR}/cycode-precommit.sh"

if cache_is_private; then
    if [ -f "${SCRIPT_PATH}" ]; then
        cp "${SCRIPT_PATH}" "${RUN_COPY}"
    fi
elif [ -n "${CACHE_REFUSED}" ]; then
    warn_cache_refused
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
        if [ -n "${CACHE_REFUSED}" ]; then
            die "could not download cycode-precommit ${VERSION} (VPN needed on every run while the cache isn't used)."
        fi
        die "could not download cycode-precommit ${VERSION} (VPN needed once)."
    fi
    if [ "$(sha256_of "${RUN_COPY}")" != "${SHA256}" ]; then
        die "cycode-precommit ${VERSION} checksum mismatch; refusing to run it."
    fi
    # Cache only what has been verified, so a failed download leaves nothing
    # behind that looks like a finished setup. Losing the cache isn't fatal.
    if [ -z "${CACHE_REFUSED}" ] && ! save_wrapper 2>/dev/null; then
        if [ -n "${CACHE_REFUSED}" ]; then
            warn_cache_refused
        else
            printf '[cycode] WARNING: could not cache the wrapper in %s; it will be downloaded again next time.\n' "${CACHE_DIR}" >&2
        fi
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
