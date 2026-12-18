# Running from source

**NOTE:** If you're just looking to run the app, try {ref}`installing from pypi <installing-from-pypi>` or using the [hosted version](https://ttnn-visualizer.tenstorrent.com/) is highly recommended.

## Front end

The current supported Node version is listed in the [.nvmrc](https://github.com/tenstorrent/ttnn-visualizer/blob/dev/.nvmrc) file. We recommend using a node version manager such as NVM for ease of use. 

We use [pnpm](https://pnpm.io/) as our package manager. Please see their guidelines for [installing pnpm on your machine](https://pnpm.io/installation).

```shell
nvm use
pnpm install
pnpm run dev
```

(back-end)=
## Back end

We use [uv](https://docs.astral.sh/uv/) to manage Python versions and dependencies. The version is pinned in [.python-version](https://github.com/tenstorrent/ttnn-visualizer/blob/dev/.python-version) and locked via `uv.lock`.

Install uv (see [uv installation](https://docs.astral.sh/uv/getting-started/installation/)), then sync dependencies:

```shell
uv sync
```

`uv sync` installs the Python version from `.python-version` if needed, creates `.venv`, and installs the project in editable mode with dev dependencies (black, isort, mypy, pytest, etc.). Use `uv run …` for backend commands — no manual activation, pyenv, or `PYTHONPATH` needed.

Starting the server

```shell
pnpm run flask:start
```

Starting with hot reload:

``` shell
pnpm run flask:start-debug
```

This sets `DEBUG=true`, which runs gunicorn with `--reload` and logs at debug level. It does not turn on Flask's debug mode; that is `FLASK_DEBUG`.

When both the frontend and backend are running you can access the app on [http://localhost:5173](http://localhost:5173), but an alternative local URI may be provided in the terminal when running `pnpm run dev`.

## CLI arguments
* `--memory-report-path` - specify the local path to the folder containing the memory report (formerly `--profiler-path`, which still works but is deprecated)
* `--performance-path` - specify the local path to the folder containing performance data
* `--tt-metal-home` - specify the path to the TT Metal repo when running directly on the machine where reports are being generated
* `--host` - set the host to bind the backend server to. Without `--server`, a host other than `localhost` or a loopback address is replaced with `localhost`: local mode never listens beyond this machine
* `--port` - set the port to bind the backend server to
* `--server` - enable server mode and bind to all network interfaces (`0.0.0.0`)
* `-d`, `--daemon` - run the backend server as a daemon process

## Environment variables

The application should run out of the box, but should you need to you can adjust certain values in the front end or back end code using a `.env` file. See [.env.sample](https://github.com/tenstorrent/ttnn-visualizer/blob/dev/.env.sample) for some of the key variables available.

### `MALWARE_SCANNER`

A command the backend runs over each memory report, performance report and NPE trace file uploaded from the browser before saving it, for example `MALWARE_SCANNER="clamscan --no-summary"`. It is unset by default. Set it on any deployment that runs with `SERVER_MODE`, since a hosted instance accepts uploads from anyone.

How the command is run:

* The value is split the way a shell would split a command line (Python's `shlex.split`), but it runs **without a shell**. Pipes, redirects, `~`, `$VAR` and `&&` are not interpreted. Wrap anything that needs them in a script and name the script.
* Each uploaded file is scanned separately, one after another. The path of the copy to scan is appended as the **last argument**.
* The command inherits the backend's environment and `PATH`. Its output is discarded.

What the exit status means:

* `0` lets the file through.
* Any other status refuses the whole upload with a 422, and none of its files are saved. The backend does not tell "found something" apart from "failed to scan". ClamAV's `clamscan` exits `1` on a find and `2` on an error, and both refuse the upload.
* A command that cannot be started (not found, not executable) also refuses the upload, as does a value that isn't a valid command line (an unbalanced quote, say) and a scan that takes longer than **300 seconds** for one file. On a timeout the scanner is killed along with its whole process group. The limit is per file and cannot be configured. Requests wait for every scan to finish, so allow for this in any proxy or load-balancer timeout in front of the app.

The copy the scanner sees:

* It is readable only by the user the backend runs as. A scanner that hands the path to a daemon running as another user cannot open it. With `clamdscan`, use `--fdpass` or `--stream`.
* It has a generated name and no extension, so a scanner that goes by file name or extension learns nothing from it.
* It is the file that gets saved: a clean copy is moved into the report folder. The scanner must leave the file where it is, unchanged.
* Under `SERVER_MODE` it is written to `<REPORT_DATA_DIRECTORY>/local/.upload-spool`, on the volume whose free space uploads reserve (`MIN_HOSTED_FREE_BYTES`). Otherwise it goes to the system's temporary directory.

What is covered: memory report folders, performance report folders and NPE traces uploaded from the browser, in local and server mode alike. Reports synced over SSH, opened from a local path or read from `TT_METAL_HOME` are never scanned, and neither are MLIR files uploaded through `/api/remote/mlir/upload` (local mode only), which go straight to the converter.

When it is unset, empty or only whitespace, uploads are saved unscanned with no warning, under `SERVER_MODE` as well. Neither startup nor `--check-config` requires it. The environment the app prints at startup shows the value as `***REDACTED***` when set and `None` when unset. Even so, do not put a credential on the command line, where the process list shows it: have the scanner read it from its own configuration instead.

### `ALLOWED_ORIGINS`

Comma-separated list of browser origins allowed to call the API and open a socket, for example `ALLOWED_ORIGINS=https://visualizer.example.com,https://ops.example.com`.

By default the app trusts only its own origin, plus the Vite dev server (`http://localhost:5173`) outside production. This matters because there is no authentication: local-only endpoints hand out SSH hosts, usernames, and report paths, so anything you add here is another page that can read them.

The app still accepts its own origin without configuration where it can recognise it: `localhost`, any IP address (so `--server` deployments reached by address work as they always have), and whatever you passed to `--host`.

Set it when the app is reached under some *other* hostname, including:

* a hosted deployment behind a reverse proxy or TLS termination;
* a separately hosted front end calling this API;
* a local install opened under a hostname of your own, such as an `/etc/hosts` alias or a tunnel's public name.

A hostname the app wasn't launched with is not trusted just because it resolves here, even via `X-Forwarded-Host`: a page on an attacker-controlled domain can point its own name at your loopback interface, and the socket handshake would otherwise accept it as same-origin. Addresses aren't affected, since no name is resolved. Setting `ALLOWED_ORIGINS` to an empty string trusts nothing beyond those self-recognised origins.

In local mode the same rule applies to every request, not only to sockets and writes: one whose `Host` header names neither `localhost`, an IP address, the `--host` address, nor the hostname of an `ALLOWED_ORIGINS` entry is answered with a 403. A wildcard (`*`) entry names no hostname. That check compares only the hostname, so it passes a listed name on any port; writes and the socket handshake still compare the whole origin, exactly, so list each origin as the browser sends it, scheme, lowercase name and port included. A listed hostname is trusted only as far as its name resolution can be: prefer an `/etc/hosts` alias to a name other machines on the network can answer for. See {ref}`troubleshooting <local-mode-host-refused>` if you reach a local install under a hostname of your own.
