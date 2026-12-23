# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Tests for the Husky launcher of IT's Cycode pre-commit scan.

The launcher runs on every contributor's commit, so the opt-in gate is what
keeps people without Cycode access from being blocked, and the SHA-256 check is
what makes running a downloaded script safe. Both are pinned here. `curl` and
`cycode` are replaced by stubs on a restricted PATH, so nothing touches the
network or a real Cycode install.
"""

import hashlib
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the launcher is a bash script"
)

LAUNCHER = Path(__file__).resolve().parents[1] / "cycode-precommit.sh"


def _launcher_pin(name: str) -> str:
    prefix = f'{name}="'
    for line in LAUNCHER.read_text().splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].rstrip('"')
    raise AssertionError(f"{name} not found in {LAUNCHER}")


# Read from the launcher so an upgrade only has to bump it there.
VERSION = _launcher_pin("VERSION")
# The real host is internal and kept out of this repo; any URL works with the stub curl.
REPO_URL = "https://gitlab.example.invalid/cycode-precommit"

# Logs its arguments, then fails or copies FAKE_CURL_BODY to the -o target.
FAKE_CURL = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_CURL_LOG"
out=""
while [ $# -gt 0 ]; do
    if [ "$1" = "-o" ]; then out="$2"; shift; fi
    shift
done
if [ "$FAKE_CURL_MODE" = "fail" ]; then
    [ -n "$out" ] && printf 'partial' > "$out"
    exit 22
fi
cat "$FAKE_CURL_BODY" > "$out"
"""

# Stands in for the upstream wrapper: reports what the launcher handed it.
FAKE_WRAPPER = """#!/bin/sh
printf 'args=%s\\n' "$*"
printf 'image=%s\\n' "$CYCODE_DOCKER_IMAGE"
printf 'self=%s\\n' "$0"
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class Harness:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.cache = tmp_path / "cache"
        self.curl_log = tmp_path / "curl.log"
        self.tmp = tmp_path / "tmp"
        self.tmp.mkdir()
        # Run a copy laid out like the repo, so the launcher's .env lookup lands
        # in tmp_path and never reads the developer's real .env.
        self.env_file = tmp_path / ".env"
        self.launcher = tmp_path / "scripts" / "cycode-precommit.sh"
        self.launcher.parent.mkdir()
        self.launcher.write_text(LAUNCHER.read_text())
        _write_executable(self.bin / "curl", FAKE_CURL)

    @property
    def cache_root(self) -> Path:
        return self.cache / "tt-cycode-precommit"

    @property
    def version_dir(self) -> Path:
        return self.cache_root / VERSION

    def install_cycode(self) -> None:
        _write_executable(self.bin / "cycode", "#!/bin/sh\nexit 0\n")

    def pin_to(self, wrapper_body: str) -> Path:
        """Copy the launcher with SHA256 rewritten to match `wrapper_body`.

        The real pin can't be satisfied by a fake wrapper, and the launcher
        deliberately has no override for it, so the copy is test-only.
        """
        digest = hashlib.sha256(wrapper_body.encode()).hexdigest()
        lines = LAUNCHER.read_text().splitlines(keepends=True)
        rewritten = [
            f'SHA256="{digest}"\n' if line.startswith("SHA256=") else line
            for line in lines
        ]
        self.launcher.write_text("".join(rewritten))
        body = self.root / "wrapper-body.sh"
        body.write_text(wrapper_body)
        return body

    def run(
        self, *args: str, umask: int = -1, **env: str
    ) -> subprocess.CompletedProcess:
        base_env = {
            "HOME": str(self.root),
            "XDG_CACHE_HOME": str(self.cache),
            "TMPDIR": str(self.tmp),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "FAKE_CURL_LOG": str(self.curl_log),
            "FAKE_CURL_MODE": "fail",
            "CYCODE_PRECOMMIT_URL": REPO_URL,
        }
        return subprocess.run(
            ["bash", str(self.launcher), *args],
            env={**base_env, **env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            umask=umask,
        )

    def curl_calls(self) -> list[str]:
        if not self.curl_log.exists():
            return []
        return self.curl_log.read_text().splitlines()

    def leftover_temp_files(self) -> list[Path]:
        return list(self.tmp.iterdir())

    def make_cache_folders(self, version: str = VERSION) -> Path:
        # Set explicitly: the launcher refuses a cache that other users can
        # write to, so these mustn't depend on the umask the tests run under.
        version_dir = self.cache_root / version
        for folder in (self.cache, self.cache_root, version_dir):
            folder.mkdir(exist_ok=True)
            folder.chmod(0o755)
        return version_dir

    def seed_cache(self, body: str, version: str = VERSION, mode: int = 0o755) -> Path:
        wrapper = self.make_cache_folders(version) / "cycode-precommit.sh"
        wrapper.write_text(body)
        wrapper.chmod(mode)
        return wrapper


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


def test_hook_mode_without_opt_in_does_nothing(harness):
    result = harness.run(CYCODE_PRECOMMIT_URL="")

    assert result.returncode == 0
    assert result.stderr == ""
    assert harness.curl_calls() == []
    assert not (harness.cache / "tt-cycode-precommit").exists()


@pytest.mark.parametrize("runner", ["cli", "docker"])
def test_set_up_hook_fetches_the_pinned_tag(harness, runner):
    # The harness's default repository URL is the opt-in; the runner only gets
    # the hook past the missing-CLI warning.
    env = {}
    if runner == "cli":
        harness.install_cycode()
    else:
        env["CYCODE_USE_DOCKER"] = "1"

    result = harness.run(**env)

    assert result.returncode == 1
    assert "could not download" in result.stderr
    [call] = harness.curl_calls()
    assert f"{REPO_URL}/-/raw/{VERSION}/bin/cycode-precommit.sh -o " in call
    assert "--connect-timeout 5" in call and "--max-time 30" in call
    assert "--proto =https" in call and "--proto-redir =https" in call


def test_cli_alone_is_not_an_opt_in(harness):
    # People install the CLI for other repos; that must not block their commits here.
    harness.install_cycode()

    result = harness.run(CYCODE_PRECOMMIT_URL="")

    assert result.returncode == 0
    assert "CYCODE_PRECOMMIT_URL is not set" in result.stderr
    assert harness.curl_calls() == []


@pytest.mark.parametrize(
    "env_text",
    [
        f"CYCODE_PRECOMMIT_URL={REPO_URL}\n",
        f'export CYCODE_PRECOMMIT_URL="{REPO_URL}"\r\n',
        f"CYCODE_PRECOMMIT_URL='{REPO_URL}'\n",
        f"  export   CYCODE_PRECOMMIT_URL = {REPO_URL}  \n",
        f"CYCODE_PRECOMMIT_URL={REPO_URL} # from IT's guide\n",
        f"CYCODE_PRECOMMIT_URL={REPO_URL}/\n",
        f"CYCODE_PRECOMMIT_URL=https://first.example.invalid\nCYCODE_PRECOMMIT_URL={REPO_URL}\n",
        f"CYCODE_PRECOMMIT_URL={REPO_URL}",
    ],
    ids=[
        "plain",
        "exported_quoted_crlf",
        "single_quoted",
        "spaced",
        "inline_comment",
        "trailing_slash",
        "last_assignment_wins",
        "no_final_newline",
    ],
)
def test_repository_url_falls_back_to_the_env_file(harness, env_text):
    harness.install_cycode()
    harness.env_file.write_text(f"# comment\nOTHER=1\n{env_text}")

    result = harness.run(CYCODE_PRECOMMIT_URL="")

    assert result.returncode == 1
    [call] = harness.curl_calls()
    assert f" {REPO_URL}/-/raw/{VERSION}/bin/cycode-precommit.sh -o " in call


@pytest.mark.parametrize(
    "env_text",
    [
        # .env.sample ships this line; filling it in without removing the `#`
        # must not opt anyone in.
        f"# CYCODE_PRECOMMIT_URL={REPO_URL}\n",
        f"CYCODE_PRECOMMIT_URL_OLD={REPO_URL}\n",
        "CYCODE_PRECOMMIT_URL=\n",
    ],
    ids=["commented_out", "longer_name", "empty"],
)
def test_env_file_lines_that_do_not_set_the_url(harness, env_text):
    harness.install_cycode()
    harness.env_file.write_text(env_text)

    result = harness.run(CYCODE_PRECOMMIT_URL="")

    assert result.returncode == 0
    assert "CYCODE_PRECOMMIT_URL is not set" in result.stderr
    assert harness.curl_calls() == []


@pytest.mark.parametrize(
    "url",
    [
        "http://gitlab.example.invalid/cycode-precommit",
        "file:///etc/passwd",
        "-Kattacker.cfg",
        "gitlab.example.invalid/cycode-precommit",
    ],
    ids=["http", "file", "curl_option", "no_scheme"],
)
def test_url_that_is_not_https_never_reaches_curl(harness, url):
    harness.install_cycode()

    result = harness.run(CYCODE_PRECOMMIT_URL=url)

    assert result.returncode == 1
    assert "must be an https:// URL" in result.stderr
    assert url not in result.stderr
    assert harness.curl_calls() == []


def test_environment_wins_over_the_env_file(harness):
    harness.install_cycode()
    harness.env_file.write_text("CYCODE_PRECOMMIT_URL=https://other.example.invalid\n")

    harness.run()

    [call] = harness.curl_calls()
    assert REPO_URL in call and "other.example.invalid" not in call


def test_env_file_is_read_not_executed(harness):
    marker = harness.root / "ran"
    harness.install_cycode()
    # The command substitution sits in the value that is actually used.
    harness.env_file.write_text(
        f"touch '{marker}'\nCYCODE_PRECOMMIT_URL=$(touch '{marker}')\n"
    )

    result = harness.run(CYCODE_PRECOMMIT_URL="")

    assert result.returncode == 1
    assert not marker.exists()
    assert harness.curl_calls() == []


@pytest.mark.parametrize("set_up_by", ["repository_url", "earlier_cache"])
def test_set_up_without_the_cli_warns_that_nothing_was_scanned(harness, set_up_by):
    # A hook run from an IDE may not see Homebrew's bin; skipping silently would
    # let staff believe the commit was scanned.
    env = {}
    if set_up_by == "earlier_cache":
        harness.seed_cache(FAKE_WRAPPER, version="v0.0.1")
        env["CYCODE_PRECOMMIT_URL"] = ""

    result = harness.run(**env)

    assert result.returncode == 0
    assert "NOT scanned" in result.stderr
    assert harness.curl_calls() == []


@pytest.mark.parametrize(
    ("args", "env"),
    [
        (("--auth-only",), {}),
        ((), {"CYCODE_USE_DOCKER": "1"}),
    ],
    ids=["explicit_mode", "docker_hook"],
)
def test_missing_repository_url_fails_before_downloading(harness, args, env):
    result = harness.run(*args, CYCODE_PRECOMMIT_URL="", **env)

    assert result.returncode == 1
    assert "set CYCODE_PRECOMMIT_URL" in result.stderr
    # The bypass only works for the hook, so only the hook's errors offer it.
    assert ("CYCODE_SKIP_PRECOMMIT=1" in result.stderr) == (not args)
    assert harness.curl_calls() == []


def test_explicit_modes_skip_the_opt_in_gate(harness):
    # `pnpm cycode:auth` must work before the CLI is installed.
    result = harness.run("--auth-only")

    assert result.returncode == 1
    assert len(harness.curl_calls()) == 1


def test_bypass_skips_the_download(harness):
    # Off VPN with a cold cache, the advertised bypass has to get the commit through.
    harness.install_cycode()

    result = harness.run(CYCODE_SKIP_PRECOMMIT="1")

    assert result.returncode == 0
    assert "skipping the Cycode scan" in result.stderr
    assert harness.curl_calls() == []


def test_checksum_mismatch_never_runs_the_download(harness):
    harness.install_cycode()
    marker = harness.root / "pwned"
    tampered = harness.root / "tampered.sh"
    tampered.write_text(f"#!/bin/sh\ntouch '{marker}'\n")

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(tampered))

    assert result.returncode == 1
    assert "checksum mismatch" in result.stderr
    assert not marker.exists()
    assert not harness.cache_root.exists()
    assert harness.leftover_temp_files() == []


def test_failed_download_cleans_up_its_temp_file(harness):
    harness.install_cycode()

    result = harness.run()

    assert result.returncode == 1
    assert harness.leftover_temp_files() == []
    # Nothing verified, so nothing that would count as set up next time.
    assert not harness.cache_root.exists()


def test_empty_cache_directory_is_not_an_opt_in(harness):
    # What a failed first download used to leave behind.
    harness.install_cycode()
    harness.version_dir.mkdir(parents=True)

    result = harness.run(CYCODE_PRECOMMIT_URL="")

    assert result.returncode == 0
    assert "CYCODE_PRECOMMIT_URL is not set" in result.stderr


def test_verified_download_runs_with_staged_default_and_pinned_image(harness):
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))

    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert "image=cycodehq/cycode_cli:" in result.stdout
    assert "@sha256:" in result.stdout
    assert "CYCODE_DOCKER_IMAGE" not in result.stderr
    assert (harness.version_dir / "cycode-precommit.sh").read_text() == FAKE_WRAPPER
    assert harness.leftover_temp_files() == []


def test_failing_scan_blocks_the_commit(harness):
    harness.install_cycode()
    body = harness.pin_to("#!/bin/sh\nexit 7\n")

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))

    assert result.returncode == 7


def test_cached_wrapper_is_reused_and_arguments_forwarded(harness):
    harness.pin_to(FAKE_WRAPPER)
    # No execute bit needed: the launcher runs its own private copy.
    cached = harness.seed_cache(FAKE_WRAPPER, mode=0o644)

    # A valid cache needs no repository URL.
    result = harness.run(
        "--repo", CYCODE_DOCKER_IMAGE="custom/image:tag", CYCODE_PRECOMMIT_URL=""
    )

    assert result.returncode == 0, result.stderr
    assert harness.curl_calls() == []
    assert "args=--repo" in result.stdout
    assert "image=custom/image:tag" in result.stdout
    # The image gets the repo and ~/.cycode mounted, so replacing the pin is announced.
    assert "overrides the pinned image with custom/image:tag" in result.stderr
    assert "not pinned by digest" in result.stderr
    # Checked and run from a private copy, so swapping the cached file after
    # the check can't change what runs.
    assert f"self={harness.tmp}/" in result.stdout
    assert f"self={cached}" not in result.stdout
    assert harness.leftover_temp_files() == []


def test_tampered_cache_is_replaced_before_running(harness):
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    harness.seed_cache("#!/bin/sh\nexit 3\n")

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))

    assert result.returncode == 0, result.stderr
    assert len(harness.curl_calls()) == 1
    assert "args=--staged" in result.stdout


def _entries(folder: Path) -> list[str]:
    return sorted(entry.name for entry in folder.iterdir())


def test_saving_the_wrapper_leaves_what_is_at_a_fixed_temp_name_alone(harness):
    # A temp name next to the wrapper that never changes can be taken already.
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    outside = harness.root / "outside.txt"
    outside.write_text("unrelated\n")
    taken = harness.make_cache_folders() / "cycode-precommit.sh.new"
    taken.symlink_to(outside)

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))

    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert outside.read_text() == "unrelated\n"
    assert os.readlink(taken) == str(outside)
    cached = harness.version_dir / "cycode-precommit.sh"
    assert not cached.is_symlink()
    assert cached.read_text() == FAKE_WRAPPER
    assert _entries(harness.version_dir) == [
        "cycode-precommit.sh",
        "cycode-precommit.sh.new",
    ]


def test_saving_the_wrapper_never_moves_it_into_a_folder_at_its_name(harness):
    # Given a folder, or a link to one, as its target, mv moves the file into it
    # rather than replacing it.
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    outside = harness.root / "outside"
    outside.mkdir()
    (harness.make_cache_folders() / "cycode-precommit.sh").symlink_to(outside)

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))

    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert "could not cache the wrapper" in result.stderr
    assert _entries(outside) == []
    assert _entries(harness.version_dir) == ["cycode-precommit.sh"]


@pytest.mark.parametrize(
    ("folder", "mode"),
    [
        pytest.param("cache", 0o775, id="xdg_cache_home-group_writable"),
        pytest.param("cache", 0o757, id="xdg_cache_home-world_writable"),
        pytest.param("cache_root", 0o775, id="cache_root-group_writable"),
        pytest.param("cache_root", 0o757, id="cache_root-world_writable"),
        # Sticky is fine above the cache, but in it anyone could add a version.
        pytest.param("cache_root", 0o1777, id="cache_root-sticky"),
        pytest.param("version_dir", 0o775, id="version_dir-group_writable"),
        pytest.param("version_dir", 0o757, id="version_dir-world_writable"),
        pytest.param("version_dir", 0o1777, id="version_dir-sticky"),
    ],
)
def test_cache_other_users_can_write_to_is_not_used(harness, folder, mode):
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    cached = harness.seed_cache(FAKE_WRAPPER)
    shared = getattr(harness, folder)
    shared.chmod(mode)
    before = cached.stat()

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))

    # The scan still runs, from a fresh download, and says why; the cache is
    # neither read nor written.
    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert f"not using the wrapper cache: {shared} is" in result.stderr
    assert f"To use the cache, run: chmod go-w '{shared}'" in result.stderr
    assert len(harness.curl_calls()) == 1
    assert _entries(harness.version_dir) == ["cycode-precommit.sh"]
    after = cached.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    # Closing it to other users' writes, as chmod go-w does, is enough, even
    # where the folder stays sticky.
    shared.chmod(mode & ~0o022)
    again = harness.run(CYCODE_PRECOMMIT_URL="")

    assert again.returncode == 0, again.stderr
    assert again.stderr == ""
    assert "args=--staged" in again.stdout
    assert len(harness.curl_calls()) == 1


@pytest.mark.parametrize("folder", ["cache_root", "version_dir"])
def test_symlinked_cache_folder_is_not_used(harness, folder):
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    harness.seed_cache(FAKE_WRAPPER)
    link = getattr(harness, folder)
    real = harness.root / "real"
    link.rename(real)
    link.symlink_to(real, target_is_directory=True)
    before = {path: path.stat().st_ino for path in real.rglob("*")}

    result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))

    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert f"not using the wrapper cache: {link} is" in result.stderr
    assert (
        f"To use the cache, replace the symlink {link} with a folder." in result.stderr
    )
    assert len(harness.curl_calls()) == 1
    assert {path: path.stat().st_ino for path in real.rglob("*")} == before


def test_version_folder_is_checked_when_the_cache_cannot_be_listed(harness):
    # Searchable but not readable: a glob of the cache folder lists nothing.
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    outside = harness.root / "outside"
    outside.mkdir()
    harness.make_cache_folders().rmdir()
    harness.version_dir.symlink_to(outside, target_is_directory=True)
    harness.cache_root.chmod(0o111)
    try:
        result = harness.run(FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body))
    finally:
        harness.cache_root.chmod(0o755)

    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert f"not using the wrapper cache: {harness.version_dir} is" in result.stderr
    assert _entries(outside) == []


@pytest.mark.parametrize(
    ("parent_mode", "refused"),
    [(0o755, False), (0o775, True)],
    ids=["private", "group_writable"],
)
def test_cache_reached_through_a_symlink_is_checked_where_it_is(
    harness, parent_mode, refused
):
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    parent = harness.root / "parent"
    real = parent / "cache"
    real.mkdir(parents=True)
    parent.chmod(parent_mode)
    real.chmod(0o755)
    link = harness.root / "link"
    link.symlink_to(real, target_is_directory=True)

    result = harness.run(
        FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body), XDG_CACHE_HOME=str(link)
    )

    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert (f"not using the wrapper cache: {parent} is" in result.stderr) == refused
    assert _entries(real) == ([] if refused else ["tt-cycode-precommit"])


def test_cache_checked_for_the_opt_in_is_the_one_used(harness):
    # A symlink in XDG_CACHE_HOME that changes later in the run must not move
    # the launcher to a cache it didn't check. mktemp is the first command run
    # after the opt-in check, so a stub changes the symlink there.
    harness.install_cycode()
    harness.pin_to(FAKE_WRAPPER)
    harness.seed_cache(FAKE_WRAPPER)
    link = harness.root / "link"
    link.symlink_to(harness.cache, target_is_directory=True)
    elsewhere = harness.root / "elsewhere"
    elsewhere.mkdir()
    _write_executable(
        harness.bin / "mktemp",
        f'#!/bin/sh\nln -sfn "{elsewhere}" "{link}"\nexec /usr/bin/mktemp "$@"\n',
    )

    result = harness.run(CYCODE_PRECOMMIT_URL="", XDG_CACHE_HOME=str(link))

    assert os.readlink(link) == str(elsewhere)
    assert result.returncode == 0, result.stderr
    assert "args=--staged" in result.stdout
    assert harness.curl_calls() == []


@pytest.mark.parametrize(
    "folder",
    ["", "tt-cycode-precommit", "tt-cycode-precommit/v0.0.1"],
    ids=["xdg_cache_home", "cache_root", "version_dir"],
)
@pytest.mark.parametrize("cli", [True, False], ids=["cli", "no_cli"])
def test_wrapper_in_a_cache_others_can_write_to_is_not_an_opt_in(harness, folder, cli):
    # Any of those users could have left it there.
    if cli:
        harness.install_cycode()
    harness.seed_cache(FAKE_WRAPPER, version="v0.0.1")
    shared = harness.cache / folder
    shared.chmod(0o777)

    result = harness.run(CYCODE_PRECOMMIT_URL="")

    # Someone set up through the cache alone is told their commits stopped
    # being scanned, but the commit goes through.
    assert result.returncode == 0, result.stderr
    assert (
        "this commit was NOT scanned: ignoring the cached wrapper, as "
        f"{shared} is a symlink or other users can write to it" in result.stderr
    )
    assert f"To use the cache, run: chmod go-w '{shared}'" in result.stderr
    assert result.stdout == ""
    assert harness.curl_calls() == []


def test_failed_download_with_the_cache_refused_says_the_vpn_is_needed_each_run(
    harness,
):
    # A cached wrapper is why later commits don't need the VPN, and a refused
    # cache never gets one.
    harness.install_cycode()
    harness.seed_cache(FAKE_WRAPPER)
    harness.cache_root.chmod(0o775)

    result = harness.run()

    assert result.returncode == 1
    assert "not using the wrapper cache" in result.stderr
    assert "VPN needed on every run while the cache isn't used" in result.stderr
    assert "VPN needed once" not in result.stderr


@pytest.mark.parametrize(
    ("xdg_cache_home", "existing_mode", "umask"),
    [
        pytest.param("cache", None, 0o002, id="made_under_a_loose_umask"),
        pytest.param(
            "new/cache", None, 0o002, id="made_with_its_parent_under_a_loose_umask"
        ),
        pytest.param("cache", 0o1777, 0o022, id="inside_a_sticky_shared_folder"),
    ],
)
def test_private_cache_is_used_as_before(harness, xdg_cache_home, existing_mode, umask):
    # A shared folder such as /tmp can hold the cache when it is sticky, since
    # only an entry's owner can rename it there.
    harness.install_cycode()
    body = harness.pin_to(FAKE_WRAPPER)
    cache = harness.root / xdg_cache_home
    if existing_mode is not None:
        cache.mkdir()
        cache.chmod(existing_mode)
    env = {"XDG_CACHE_HOME": str(cache)}

    first = harness.run(
        FAKE_CURL_MODE="ok", FAKE_CURL_BODY=str(body), umask=umask, **env
    )
    # With no repository URL, the cached wrapper is both the opt-in and the
    # only copy there is.
    second = harness.run(CYCODE_PRECOMMIT_URL="", umask=umask, **env)

    for result in (first, second):
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        assert "args=--staged" in result.stdout
    assert len(harness.curl_calls()) == 1
    version_dir = cache / "tt-cycode-precommit" / VERSION
    assert _entries(version_dir) == ["cycode-precommit.sh"]
    # Every folder the launcher made is private, whatever the umask.
    made = [version_dir, *version_dir.parents]
    made = made[: made.index(harness.root)]
    if existing_mode is not None:
        made.remove(cache)
    for folder in made:
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder


def test_husky_hook_calls_the_executable_launcher():
    hook = LAUNCHER.parents[1] / ".husky" / "pre-commit"
    commands = [
        line.strip()
        for line in hook.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    # Bare and last: arguments would skip the opt-in gate, and `|| true` would
    # stop a failed scan from blocking the commit.
    assert commands == ["lint-staged", "scripts/cycode-precommit.sh"]
    assert os.access(LAUNCHER, os.X_OK)
