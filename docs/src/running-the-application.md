# Running the application

After installation run `ttnn-visualizer` to start the application. If the app does not open automatically in your browser you can navigate to `http://localhost:8000`.

Data can be loaded from your local file system or remotely via ssh.

## Loading local data 

<img width="595" alt="Local folder upload" src="https://github.com/user-attachments/assets/8fce6283-689b-4389-b8c5-4f77a76ae8e9" />

For both memory and performance reports, TT-NN Visualizer expects the relevant files to be in their own directories. Ensure that the directory you select contains the necessary files for the input type you are working with.

Please note that currently NPE data can only be loaded locally on the NPE screen.

## Loading remote data

<img width="595" alt="Remote folder sync" src="https://github.com/user-attachments/assets/366ae8cd-ee5a-4dfe-a7f0-3229df003c6f" />

Loading data remotely requires you to have SSH access to the relevant machine. You will have to specify paths on the remote machine to look for memory and performance reports.

<img width="615" alt="Remote connection fields" src="https://github.com/user-attachments/assets/973ef716-8b7f-4986-919d-c904a56aa4dc" />

You can have multiple memory reports on the remote paths, but they must be separated into their own folders.

The application will sync the files from the remote server to your local machine for analysis.

**Need help setting up SSH?** See our [Remote Sync guide](./remote-sync.md) for detailed SSH setup instructions.

## Preload data on launch

The `ttnn-visualizer` command supports CLI arguments for passing custom data paths:

* `--memory-report-path` - specify the local path to the folder containing the memory report (formerly `--profiler-path`, which still works but is deprecated)
* `--performance-path` - specify the local path to the folder containing performance data
* `--tt-metal-home` - specify the path to the TT Metal repo when running directly on the machine where reports are being generated

These options allow you to pass the folders when starting the visualizer, instead of uploading the memory and performance
report files from the browser after loading the site. This can be used for starting `ttnn-visualizer` from other tools
with the data preloaded, or for restarting the visualizer with the same data, without having to upload it again.

```bash
ttnn-visualizer --memory-report-path ~/Downloads/report/generated/ttnn/reports/17274205533343344897 --performance-path ~/Downloads/report/generated/profiler/reports/2025_02_24_23_17_27
```

### TT-Metal Home

If reports are being generated on a machine which is accessible from your local workstation,
the `ttnn-visualizer` command can be run directly on the remote machine and load reports
directly from the directory specified by the `--tt-metal-home` CLI arg or the `TT_METAL_HOME`
env var.

When running this way, reach it from your workstation through an SSH tunnel rather than
over the network:

```bash
ssh -L 8000:localhost:8000 <remote-machine>
```

then open [http://localhost:8000](http://localhost:8000) locally. Without `--server` the
visualizer runs in local mode, which serves that machine's files without authentication, so
it only ever listens on the machine's loopback interface: a `--host` or `HOST` naming any
other address is replaced with `localhost`, and a warning says so. A local-mode server started
some other way, such as `gunicorn` or `flask run` on a wider address, still listens there, but
the app answers 403 to every request whose connection does not come from a loopback address.
It also answers 403 to a request addressed to any name but the machine's own: open it as
`localhost` or by IP address, as the tunnel above does. To reach it under another hostname,
see {ref}`the troubleshooting entry <local-mode-host-refused>`.
A request relayed by something on the machine itself, such as the SSH tunnel above or a local
reverse proxy, arrives from loopback and is served, unless the server rewrites the client
address (`REMOTE_ADDR`) from a header, as uvicorn does by default for a proxy on `127.0.0.1`
(`FORWARDED_ALLOW_IPS`); the request is then judged by the client the header names. A relay
on the machine that accepts connections from other machines passes their requests on the same
way, so they are served too: a service-mesh sidecar such as Istio's Envoy,
`kubectl port-forward --address 0.0.0.0`, a tunnel such as ngrok or cloudflared, or a VS Code
port forwarded with public visibility. Run the visualizer with `--server` behind any of these.
In local mode, one that passes requests on under a hostname of its own is refused unless
`ALLOWED_ORIGINS` lists that hostname.
A proxy that reaches the server over a unix socket instead (`gunicorn -b unix:/path`) gets a
403 on every request, because a unix socket reports no IP address
([#2678](https://github.com/tenstorrent/ttnn-visualizer/issues/2678)). When working directly
with the TT-Metal home directory, the remote sync and upload features are disabled, and you
can see the reports generated on that machine only.

Report deletion is disabled in this mode too: the reports listed belong to the TT-Metal
checkout, which `ttnn-visualizer` reads but does not manage. The delete control is hidden,
and the `DELETE /api/profiler/<name>` and `DELETE /api/performance/<name>` routes refuse
with a 403.

This feature is intended for custom tools and integrations only, that bypass the default ways
of loading data into `ttnn-visualizer`.

### Running in a container

A container runs in local mode and listens on its own loopback interface unless server mode is
on (`--server`, or `SERVER_MODE=true`), so a published port (`docker run -p 8000:8000`) is not
reachable without it. Either:

- run it in server mode, the posture of the hosted deployment: reports are uploaded, and local
  paths, remote sync and other local-only features are off. Server mode needs a `SECRET_KEY`,
  and it needs **HTTPS** in front of it, such as a reverse proxy terminating TLS: its session
  cookies are marked Secure, so a browser reaching it over plain HTTP never sends them back,
  loses its session, and is refused the reports it uploaded. Behind a proxy, also set `ALLOWED_ORIGINS` to the
  origin the browser uses (see [running from source](running-from-source.md)). Server mode
  keeps an uploaded report or NPE trace for a week (`HOSTED_UPLOAD_RETENTION_HOURS`, 168 by
  default), then deletes it, and a tab still open on it is told the report was not found. A
  browser session also keeps only the newest ten uploads of each kind
  (`SESSION_MAX_UPLOADED_REPORTS`); an older one is deleted when it drops off that list,
  unless a tab has it open then, in which case it stays until its week is up. Keep a
  local copy of any report you want to come back to; or
- keep local mode and reach it from the same machine, for example with host networking
  (`docker run --network host`) and an SSH tunnel as above.
