# Troubleshooting

## No SSH keys found

<img width="492" alt="SSH key error" src="https://github.com/user-attachments/assets/3f7f9983-f92d-4900-9321-9d46c6355c36" />

Check your local ssh agent has your ssh key by running:

```shell
ssh-add -L
```

If your key isn't present, run the following on your local machine:

```shell
ssh-add
```

## Unable to find Python modules

```shell
rm -rf .venv
uv sync
```

Then {ref}`follow the steps <back-end>` if problems persist.

## Missing distutils package

Remove the virtual environment and resync dependencies:

```shell
rm -rf .venv
uv sync
```


## Event synchronization is not supported during trace capture

Report generation in TTNN is not compatible with trace capture. If you see this error,
it likely means that trace capture has been enabled in TTNN. This is not
a setting in TT-Metal or TTNN, but rather a hard-coded value in several of the models
and demos.

How trace capture is enabled depends on the model or demo. In some cases you will see
`enable_trace = True` in the Python code. In other cases it may be enabled by a
`--enable_trace` CLI arg. Some tests use the PyTest `parametrize` decorator to run the
demo both with and without trace capture.

Models or demos that have trace capture enabled need to be modified to not use that
feature in order for report generation to work.


## Pytest Timeout

Report generation when running models with `pytest` can sometimes take longer than the
default timeout value:

```
Failed: Timeout (>300.0s) from pytest-timeout.
```

This can be resolved by passing a `--timeout <timeout>` value to the `pytest` command,
with a larger timeout value than the default. For example:

```shell
python -m tracy -r -v -m pytest --timeout 900 /path/to/demo.py
```

(local-mode-host-refused)=
## "Local mode answers only to this machine's own names"

Without `--server`, the visualizer answers a request only when its address names the
machine itself: `localhost`, an IP address such as `127.0.0.1` or `[::1]`, or the address
passed to `--host`. Under any other hostname every request gets a 403 with this message,
the page itself included. This stops a web page that points its own domain name at your
machine from reading your reports and SSH configuration.

You will see it when you open a local install through:

- an alias in `/etc/hosts`, an mDNS name such as `mybox.local`, or a `*.localhost` name;
- a proxy or forwarder that rewrites or duplicates the `Host` header, since only a plain
  name or address with an optional port is accepted;
- a tunnel or forwarder that gives it a public hostname, such as ngrok or cloudflared.

Either open it as `http://localhost:8000` (or by IP address) instead, or add the origin
your browser uses to `ALLOWED_ORIGINS` and restart, for example:

```shell
ALLOWED_ORIGINS=http://localhost:8000,http://visualizer.internal:8000 ttnn-visualizer
```

List the origin exactly as the browser's address bar shows it: scheme, lowercase name and
port. The page and its reads accept a listed hostname on any port, but uploads, opening a
report and the live connection compare the whole origin, so an entry with another port or
another case leaves the app half-working. Listing a name
tells the visualizer to trust whatever that name resolves to, so list only a name your own
machine decides, such as an alias in `/etc/hosts`. Avoid names other machines can answer
for: anyone on the same network can claim an mDNS name like `mybox.local`, and a page
served under it could then read your local install. See
`ALLOWED_ORIGINS` in [running from source](running-from-source.md) for what listing an origin
allows. To serve other machines, use `--server` instead.

(report-left-mid-write)=
## A report was left part-way through a write

The visualizer opens a report's database read-only, so it cannot finish a write that
the run producing the report left unfinished. When a `-journal` file sits beside the
database, a memory report answers "The memory report's database cannot be read as it
is" and an upload of the folder is refused.

- If the run is still going, wait for it to finish, then copy, sync or upload the
  report again.
- If the run was interrupted, run it again.

A report from an interrupted run can also be made readable where it is, up to its last
completed write.

**Only for a report from your own run, on the machine that ran it.** The command below
opens the database read-write, and SQLite then acts on whatever journal sits beside
it, which can delete other files. Never run it on a report someone sent you, a folder
synced from a shared host, or one you cannot account for.

In the report's folder on that machine:

```shell
python3 -c "import sqlite3; sqlite3.connect('file:db.sqlite?mode=rw', uri=True).execute('PRAGMA integrity_check')"
```

If the database beside the journal has another name, put that name in place of
`db.sqlite`: the command stops with "unable to open database file" when it does not
find the file. Then copy, sync or upload the report again.

(cluster-descriptor-missing)=
## Missing cluster descriptor 

The cluster layout view reads `cluster_descriptor.yaml` from the same folder as `db.sqlite` for the active memory report (for example `${TT_METAL_HOME}/generated/ttnn/reports/<report_folder>/cluster_descriptor.yaml`), but sometimes it has not been generated.

Run topology to generate the cluster descriptor.

   ```shell
   "${TT_METAL_HOME}/build/tools/umd/topology"
   ```

By default it will be output into a temporary directory `{temp_directory}/umd_XXXXXX/` which will be picked up when you generate your memory report.