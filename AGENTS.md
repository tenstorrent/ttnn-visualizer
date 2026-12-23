# Agent guidance for TT-NN Visualizer

This file orients coding agents and contributors who work on this repository.

## Purpose

TT-NN Visualizer lets users inspect **memory** and **performance** reports produced when using the Tenstorrent **TTNN** library (with TT-Metal). The UI is built around loading, browsing, and analyzing those reports—not general-purpose ML training or arbitrary workloads.

**"Memory report" and "profiler report" are the same thing:** the `db.sqlite` database (with its `config.json`) that TTNN writes for a run. User-facing text says "memory report"; it was once called the profiler report, and code still uses that name — `profiler_path`, `profilerPath`, `activeProfilerReport`, `ReportKind.PROFILER`, `/api/profiler`, and the deprecated `--profiler-path` (now `--memory-report-path`). In this codebase, `profiler` means the memory report unless it is about the **device profiler** or Tracy (the device log, `generated/profiler/reports/`), which produce the *performance* report. Write "memory report" in new user-facing text.

## Where reports come from

Reports can reach the app in several ways:

- **Upload** through the application.
- **Sync from a remote machine** over SSH.
- **Local TT-Metal tree** when the app runs on the same machine as TTNN/TT-Metal: default/conventional locations include paths under the TT-Metal checkout such as `tt-metal/generated/ttnn/reports/` and `tt-metal/generated/profiler/reports/` (memory vs performance report outputs).

When changing ingestion, sync, or path logic, keep these flows and paths in mind.

## Deployment and security posture

The app ships in two first-class shapes, and changes should work in both unless a feature is explicitly local-only:

- **Local install** on the engineer's own machine — full feature set, including local filesystem access, uploads, and remote SSH sync.
- **Hosted** at **ttnn-visualizer.tenstorrent.com** — runs with `SERVER_MODE` enabled, so `@local_only` endpoints return 403 and the frontend hides the matching UI via `getServerConfig()`.

Treat the hosted deployment as **multi-user and untrusted-input**: requests can come from anyone, instances are not mutually trusted, and uploaded payloads must be validated rather than blindly parsed. Authentication is not part of the app's model, so the controls below carry the security posture between them and a change can weaken any of them:

- **Local mode listens on loopback only.** Local mode takes filesystem paths from the caller, so without `SERVER_MODE` any non-loopback `HOST` or `--host` is replaced with `localhost` (`DefaultConfig._keep_local_mode_on_loopback`), containers included (ITSEC-595), and the app refuses any request from another machine, whichever server started it (`_refuse_other_machines`, `app.py`). The same guard refuses any request whose `Host` header names neither this machine (`localhost`, an IP address, the `--host` it was launched with) nor an `ALLOWED_ORIGINS` host: a page whose name was rebound to 127.0.0.1 is same-origin with the app, so nothing else stops it reading. Reaching the network is what `SERVER_MODE` is for. Don't add a bind, listener or exception that serves local mode beyond this machine. [More](./CONVENTIONS.md#local-mode-listens-on-loopback-only).
- **`@local_only`** decides *who may call what*. It returns 403 under `SERVER_MODE`, and the matching UI is hidden via `getServerConfig()`. When adding endpoints, sockets, or data flows, decide consciously whether they're safe under `SERVER_MODE`, and gate genuinely local-only features on **both** backend and frontend.
- **`ALLOWED_ORIGINS`** decides *which pages may call us at all*. Nothing is authenticated, and `@local_only` endpoints hand out SSH host, username, and local path metadata, so on a local install CORS is what stops a page served from another localhost port reading it; it does nothing against a page that is same-origin by DNS rebinding, which the `Host` check above refuses instead. It defaults to the narrowest set that still works, and the same allowlist gates the socket.io handshake (`build_socketio_origin_check`) because sockets carry the same instance-scoped data. CORS only withholds a response, so on a local install the same check also refuses any POST/PUT/PATCH/DELETE whose `Origin` (or `Referer`) is another origin, another localhost port included (`_refuse_cross_site_writes`, `app.py`); a request with neither header passes. Don't widen it for convenience.

- **A stack-trace source path comes from the caller.** `GET /api/remote/stack-trace/read` and `/test` look `?filePath=` up on this machine or over the instance's SSH connection only when the loaded report names it (`_may_look_up_stack_source`, `views.py`): over SSH the read is `cat` on any absolute path. Don't add a route that reads a caller's path on the remote host without the same check. [More](./CONVENTIONS.md#a-stack-trace-source-path-comes-from-the-caller).

- **A request the SPA makes from its own URL is same-origin**, so `ALLOWED_ORIGINS` never sees it: any page or link can trigger what the app does on load from its URL parameters (`openReportFromLink`). Give an endpoint reached that way the decision a cross-origin one gets — `POST /api/instance/local-paths` is `@local_only` and opens only a resolved directory holding a report's files, which narrows what a link can open without vouching for it: a page that plants a `db.sqlite` can link to it. Clicks in a framed app are same-origin too, so every response the Flask app serves refuses framing (`_refuse_framing`, `app.py`), as does the Vite dev server (`server.headers`, `vite.config.ts`); don't add a setting that allows it. [More](./CONVENTIONS.md#nothing-may-frame-the-app).

See [CONVENTIONS.md](./CONVENTIONS.md#trust-boundaries) for what each boundary does and does not cover — in particular, the app derives its own origin from the request only for hosts that can only mean this machine (an IP address, `localhost`, or the `--host` it was launched with), so a proxied hostname needs configuring; and the allowlist governs which *other* origins may talk to us, not what a socket event may reveal, so emits still need scoping to their own instance.

### Startup requirements

A **startup requirement** is a condition on an operator-supplied value that has already parsed, checked after `Config` is built. They are declared as data in `backend/ttnn_visualizer/startup_requirements.py`, never as a `raise` in `create_app`. [Full rules and rationale](./CONVENTIONS.md#startup-requirements).

- **New requirements ship staged.** Set `enforced_from` to a *later* release than the one you introduce the requirement in, unless you can show every deployment that exists today already complies. Until that release an environment that does not comply starts and logs a warning, which is the window operators need to change a value provisioned outside this repository. `introduced_in == enforced_from` is a deliberate, reviewable claim, not the default.
- **CI cannot catch this class of change, by construction.** Our suites check a validator against an input CI supplies; real deployments supply their own. `v0.102.0` made a new condition fatal at boot, every test passed, and every hosted worker restart-looped (#2004). Adding or tightening a requirement means answering *"does every deployment that exists today already satisfy this?"* from outside the diff.
- **Adding or tightening one touches four places on purpose:** the registry, its literal pin and input vectors in `tests/test_startup_requirements.py`, the operator-facing table in `docs/src/startup-requirements.md` (a parity test enforces it), and — for a threshold that carries a policy decision — a test pinning the literal value rather than the constant.
- **Settings that fail while *parsing* are outside the registry and have none of its controls.** `_STRICT_BOOLEANS` and the `MAX_CONTENT_LENGTH` parser raise inside `Config.__init__`, before `create_app` can apply anything, so tightening one is the #2004 class with no staging, no preflight row and no test that notices. Prefer a lenient parse plus a registry entry; if you must tighten a parse, document it and verify deployments by hand.
- **`ttnn-visualizer --check-config` answers "will this release boot here?"** against a target environment without starting anything; exit `0` is the contract a deploy gate reads.

## Python environment

- Use **[uv](https://docs.astral.sh/uv/)** to manage Python versions and dependencies. The pinned version is in [`.python-version`](.python-version) (currently 3.10.16); run `uv python install` to install it, then `uv sync` to create `.venv` and install the project editable.
- Supported versions are Python 3.10–3.14 (`requires-python` in `pyproject.toml`).
- Run backend commands via **`uv run`** (e.g. `uv run python -m ttnn_visualizer.app` or `pnpm run flask:start`).

Backend package layout lives under `backend/`; `uv sync` makes `ttnn_visualizer` importable without `PYTHONPATH`.

## Architecture (high level)

- **Flask** exposes APIs, file/sync plumbing, and gateway-style behavior.
- **React** (Vite-built SPA under `src/`) holds **most product and visualization logic**. Backend changes are often thin routes, proxies, or services—not a second copy of report semantics.

If you mainly work in Python, you still benefit from knowing that many behaviors live in the frontend; for UI-only issues, prefer `src/` and API contracts over growing Flask-only business rules.

## HTTP API conventions

- **Instance scoping:** Report-backed routes (operations, tensors, buffers, metadata, stack-trace, etc.) expect **`instanceId` as a query parameter**. The React app’s `axiosInstance` injects it on every request from session storage / URL; paths do not embed instance IDs.
- **`/api/remote` subtree:** Remote SSH flows are grouped under **`/api/remote/...`**. Canonical names include `POST /api/remote/profiler-reports`, `POST /api/remote/performance-reports`, `POST /api/remote/test`, `POST /api/remote/sync`, `POST /api/remote/use`, and `GET /api/remote/ssh-config-hosts`.
- **GET vs POST:** Read-only requests that take no SSH connection material use **GET** — the stack trace file checks **`GET /api/remote/stack-trace/test`** and **`GET /api/remote/stack-trace/read`** with `?filePath=...`, which is looked up outside the report only when the report names it, and **`GET /api/remote/ssh-config-hosts`**, which reads the local `~/.ssh/config` and takes no parameters at all (never a caller-supplied path). **POST** is used where the body carries SSH connection material (folder listing, sync, use, test).

## Running the app from a development checkout

Prerequisites: **Node** + **pnpm** (see `package.json` `engines`) and an activated **Python virtual environment**.

- **`FLASK_ENV=development`** (or unset) — frontend dev. Run **`pnpm dev`** (Vite, hot reload) and **`pnpm flask:start-debug`** in parallel.
- **`FLASK_ENV=production`** — Flask serves the built SPA. Run **`pnpm build`** after frontend changes, then `pnpm flask:start-debug`. Suits Python-focused developers who rarely touch the UI.

## Code quality and linting

### Backend

All **Python** code in this project should satisfy **Black**, **isort**, and **mypy** as configured here. The exact `pnpm` wrappers live in **`package.json`** (for example `flask:lint`, `flask:format`, `flask:mypy`); use those scripts so flags and paths stay consistent with CI.

### Frontend

`tsconfig*`, **ESLint**, **Stylelint**, and **Prettier** are the source of truth for TypeScript/React and stylesheet work (`.css`, `.scss`, `.sass`). Match the style already in the file you're editing and keep typing strict. Don't add lint suppressions unless explicitly requested — assess whether the warning is right first (it usually is). Format only the code you touched; don't reformat unrelated paths. All frontend changes should pass **`pnpm lint`** (`pnpm lint:fix` for auto-fixes).

### SPDX

New source files need a valid SPDX header in the project format with the **current year**. Validate with **`pnpm lint:spdx`**. Don't bump the year when editing existing files.

## Repository and issue tracking

Development happens on GitHub under:

- **Organization:** `tenstorrent`
- **Repository:** `ttnn-visualizer`

When looking up **issues, pull requests, or releases**, use **github.com/tenstorrent/ttnn-visualizer** as the canonical source.

### Pull request base branch

Open pull requests with **`dev`** as the base branch by default.

## Code style and conventions

> See [`CONVENTIONS.md`](./CONVENTIONS.md) for the expanded reference — same rules as below, with examples, file/line references, and rationale.

### Comments

- Comments must explain **why**, not what. Avoid restating what the code obviously does (`// increment counter`, `// import module`). Don't narrate the change you're making in a comment (`// Fixed the bug by adding a guard`).
- Preserve `//` placeholder lines inside multi-line array/object literals where they already exist — they intentionally prevent auto-formatters from collapsing the line.
- Stale comments are bugs. If you change behaviour, update or delete the comment.

### TypeScript

- Prefer **named enums** over inline string-literal unions when the union has semantic meaning (e.g. `enum NodeRelation { Input = 'input', Output = 'output' }` rather than `'input' | 'output'`). Use string-valued enums so the runtime values match the previous union — bare `enum NodeRelation { Input, Output }` is a numeric enum (`Input = 0`, `Output = 1`) and silently breaks string comparisons. One-off booleans/flags don't need enum promotion.
- When using third-party generic containers (`DataSet<T>`, `Map<K, V>`), spell out the type parameter rather than relying on inference that obscures intent.
- Respect `react-hooks/exhaustive-deps`. If you suppress it, add a one-line comment explaining the trade-off and why the missing dep is intentionally stable.
- Default to **`interface ComponentNameProps`** for component props (the `Props` suffix is required), declared immediately above the component. Reserve `type` for unions, generic-constrained mappings, and `Omit`/`Pick` derivations.
- Don't annotate components with **`React.FC`**, **`FC`**, or **`React.FunctionComponent`**. Type props directly on the function (`function Foo({…}: FooProps)` / `const Foo = ({…}: FooProps) =>`). Components with children declare **`children: ReactNode`** on `FooProps`.
- Primary React UI in **`src/components`** and route pages in **`src/routes`** **default-export** the main component. Named extras (types, constants, small subcomponents) are fine on the same module. A hook or utility module with one primary export may follow the same default-plus-named-extras pattern; modules of peer exports stay **named**. Do not convert a file's export style when editing it for another reason.
- Prefer **`null`** over **`undefined`** for intentional “no value” in your own state, return types, and API-shaped data (`T | null`, default `null`). Keep **`undefined`** for optional properties, omitted keys, and third-party signatures you cannot change.

### CSS / SCSS

- Don't hardcode colour values in TS/TSX. Promote to a CSS custom property in `src/scss/_base.scss` (e.g. `--graph-focused-node: #f6bc42;`), then expose it through `GRAPH_COLORS` in `src/definitions/GraphColors.ts` via the `cssVar()` helper. Components read colours through `GRAPH_COLORS`, or through a getter such as `getPerfChartChrome()` where the module can be evaluated outside the app tree that `main.tsx` starts after importing `index.scss`, such as directly by a test (say where in its docstring), never from a literal — [read on use](./CONVENTIONS.md#read-on-use-when-the-value-is-needed-before-the-stylesheet-is-guaranteed-to-have-applied).
- The same rule applies to magic layout numbers used in more than one place — promote to a SCSS variable or CSS custom property.
- In component-local SCSS, prefer app-owned classnames over direct `.bp6-*` selector overrides; reserve Blueprint-wide overrides for `src/scss/_blueprintjs.scss`.
- React Flow puts `.react-flow*` classes on every flow, so a graph view's sheet nests each React Flow rule under the view's own root (`.operation-graph-react-flow`, `:where(.mlir-view-pane)`). Only colours every view shares go app-wide, in `src/scss/_reactFlow.scss`; `tests/reactFlowStyleScope.spec.ts` enforces this.
- Theme Blueprint through its `--bp-*` design tokens, set in `src/scss/_blueprintjs.scss`: intent tokens on `:root`, dark surface and typography tokens on `.bp6-dark`, matching where Blueprint declares them. Reach for a configured Blueprint map or a selector override only where the token-derived colour is off-brand or hard to read, and say why next to it — [read more](./CONVENTIONS.md#blueprint-theming).
- Use **`@use`**, never `@import` (deprecated by Sass, already migrated). `as *` for tokens meant to be ergonomic at call sites (colour variables); a short namespace for everything else (`variables.$base-font`).
- **Partials carry a leading underscore, component stylesheets don't.** Shared partials, definitions, and mixins live in `src/scss/` as `_base.scss` / `definitions/_colours.scss` / `mixins/_scrollShade.scss`; component sheets live in `src/scss/components/` and are **PascalCase** matching their component (`OperationDetailsComponent.scss`).
- Import stylesheets through the **`styles/`** alias (`import 'styles/components/SearchField.scss'`), which maps 1:1 to `src/scss/`, rather than relative `../scss/...`. Keep its three definitions in sync — `tsconfig.json`, `vite.config.ts` and `tests/helpers/compiledStylesheets.ts` — and don't add more — [read more](./CONVENTIONS.md#stylesheet-imports-go-through-the-styles-alias).

### Lint discipline

- Pre-existing lints in code you didn't touch are not yours to fix in unrelated PRs. Surface them if they matter; don't sprawl scope.
- Lint suppressions (`// eslint-disable-next-line ...`, `# type: ignore`, etc.) require an explanatory comment on the same or preceding line.
- When a lint warning looks wrong, assess its **validity** before reaching for a suppression. Many warnings point at a real latent issue worth fixing properly (e.g. ref-read-in-render warnings often signal a stable-singleton pattern that could be expressed more cleanly).

### Testing

- Frontend: **Vitest** + `@testing-library/react` (`pnpm test`).
- Backend: **pytest** with `caplog`, `tmp_path`, and the shared **`client`** fixture (Flask's `app.test_client()`, defined in `backend/ttnn_visualizer/tests/conftest.py`) for endpoint tests. A fixture that builds its own app takes its settings from **`base_test_settings`** (`tests/fixture_settings.py`) rather than a hand-rolled dict — `test_every_app_under_test_is_built_from_the_shared_baseline` enforces it.
- Frontend tests live in **`tests/` at the repo root**, not co-located with source. Use **`.spec.ts`** for non-React tests and **`.spec.tsx`** when the test renders JSX — never `.test.ts(x)`. Shared harnesses go in `tests/helpers/`, JSON fixtures in `tests/data/`.
- Backend: pass parameters via **`client.get(url, query_string={...})`** — don't string-concatenate URLs, which drifts and produces empty-string params the backend then has to disambiguate from `None`.
- When mocking, **patch where the symbol is bound** (the consumer module, e.g. `ttnn_visualizer.views.read_stack_source_local`), not where it's defined. A patch that "isn't taking" is almost always pointing at the source module.
- For larger test suites — characterisation tests, refactor regressions — build **shared fixture helpers** (see `tests/mlirFixtures/builders.ts`) and **cross-cutting invariant checks** (see `tests/mlirFixtures/invariants.ts`) instead of repeating ad-hoc setup.

### Canvas and rendering performance

Applies on touch to views that draw data-proportional visuals (NPE chip cluster and timeline). Each rule's failure mode is spelled out in [CONVENTIONS.md](./CONVENTIONS.md#canvas-and-rendering-performance) — they are all correctness bugs, not just slow paths.

- **Downsample to at most one column per *device* pixel, summarised with a `max`** — never one rect or DOM node per datum when the data outnumbers the pixels. A mean or last-wins reduction hides spikes. Keep the reduction pure and separate from colour mapping (`src/functions/reduceToColumns.ts`).
- **Cap the raster scale** (`MAX_BACKING_SCALE`). Backing stores grow with the square of `devicePixelRatio` × on-screen scale; uncapped, elements render blank rather than slow.
- **High-frequency feedback gets its own layer, never state.** Move hover markers and playheads imperatively via a ref or in CSS; prefer a positioned element to a second canvas for a single line. Cache `getBoundingClientRect()` for hit-testing with a bounded lifetime.
- **`memo()` makes prop stability a contract.** Every prop is a primitive, a `useCallback`-stable handler, or a memoized value — no inline lambdas or fresh literals from callers. Prefer a shared frozen constant to `?? []`, and narrow handler props to the narrowest signature that works.
- Derive an ancestor's effective scale by **measuring the element**, not by threading its zoom down as a prop.

### Frontend data integrity

- Prefer **client-side JSON validation** for user-uploaded JSON before the backend parses it. Surface validation errors with a friendly UI message rather than a 5xx round-trip. Use `try { JSON.parse(...) } catch (e) { ... }` and shape-check predicates.

### Agent-facing tools

- The MCP surface lives in **`backend/ttnn_visualizer/agent/`** and reads the query classes directly with an **explicit canonical projection**, never a route's view defaults (which hide host ops and merge devices). Tools return **aggregates or capped slices, never the whole report**, and a number that can mislead — a total over a partitioned run, cycles summed across cores — carries its caveat in the response. Rationale and the #1883 precedent: [CONVENTIONS.md](./CONVENTIONS.md#agent-facing-tools). User-facing docs: [docs/src/agent-tools.md](./docs/src/agent-tools.md).
- **A report is untrusted input to the tools.** Resolve a handle through `ReportRegistry.get` before opening any report file (it refuses a folder holding a link out of itself or into a folder below, anything but regular files and folders, or one it cannot list), never return report text uncut (`server` applies `bounds.bounded_answer` and a `MAX_ANSWER_BYTES` ceiling to every answer; a prose field goes in `LONG_ANSWER_FIELDS` or is named `*_note`), and never join report values into `caveat`, `note` or `projection` without capping their count and checking their shape (`bounds.named_numbers`, `tools.named_sub_devices`). [More](./CONVENTIONS.md#a-report-is-untrusted-input-to-the-tools).
- **The developer notes are [`backend/ttnn_visualizer/agent/README.md`](./backend/ttnn_visualizer/agent/README.md):** which module holds what, which TS function each port restates and how the parity goldens hold it, and the rule that a JavaScript read a port needs goes in `js_values.py`. Read it before changing a port.
- **Adding a tool touches two places on purpose:** `_tool_table` in `server.py`, and the tool table in [docs/src/agent-tools.md](./docs/src/agent-tools.md) in the same change. That page is not a description of the surface, it is the only one an agent's reader ever gets — a tool registered but undocumented is invisible to the client that would have chosen it, and a caveat that never reaches the page is one an agent acts without. Where a tool's answer needs a caveat to be read correctly, the prose beside the table is where it goes. See #2036.
- **A rule every tool shares goes in `INSTRUCTIONS`** (`server.py`), which `initialize` returns and a client puts in the system prompt; each tool's description keeps its own caveats, and every `_tool_table` entry has a `title`.

### Upload security

- All **single-file** upload handlers must apply `Path(filename).name` to the user-supplied filename before composing a destination path, and carry a regression test that submits a crafted traversal filename and asserts where the file lands. `.name` is not a full cross-platform sanitiser — backslash and drive-letter forms survive it — and the **folder-upload** branch uses a resolved-path containment check instead, not this collapse. The report folder name is client input too: it must be one plain path segment, enforced in `validate_files` and `construct_dest_path` (ITSEC-561). Both caveats: [CONVENTIONS.md](./CONVENTIONS.md#upload-security).
- **A report's database is opened read-only, through `read_only_connection`** (`read_only_sqlite.py`), never a bare `sqlite3.connect(path)`: opened read-write, SQLite deletes the file a crafted `db.sqlite-journal` names. Uploads refuse a `*-journal` part and drop a `*-shm`, and a sync or re-upload removes the side files an earlier copy left (`remove_stale_side_files`). [More](./CONVENTIONS.md#a-reports-database-is-opened-read-only).
- **The same connection bounds what a report's database can cost**: it refuses a schema holding a view, trigger, virtual table or generated column (`ReportDatabaseRefused`, 409), turns `trusted_schema` off, and stops reads past half the worker's timeout of SQLite's time hosted (at most 30 s), 120 s elsewhere (`ReportQueryDeadlineExceeded`, 503), by a progress handler and a watchdog thread. A hosted upload is also checked for damaged pages. It overrides `execute` itself, as Python 3.11+ bypasses `cursor()` there: run its tests on 3.11+ after changing it. [More](./CONVENTIONS.md#a-reports-database-is-read-within-bounds).
- **A report's YAML descriptors are parsed with `load_descriptor` / `load_descriptor_documents`** (`descriptor_yaml.py`), never `yaml.safe_load`: they refuse aliases, which expand exponentially when serialised, numbers long enough to parse in quadratic time, and what JSON cannot hold, and cap the size under `SERVER_MODE`. [More](./CONVENTIONS.md#descriptors-are-parsed-without-aliases).
- **The hosted session cookie holds upload names, never server paths:** it is signed, not encrypted, so record an upload with `_record_hosted_upload`. [More](./CONVENTIONS.md#upload-security).
- **A hosted upload reserves room on the upload volume before and as its body is read:** a new upload route takes `@hosted_upload_space_required` (`hosted_uploads.py`) after `@hosted_instance_owner_required`, and hosted code that writes derived bytes for an upload, such as an index or a sidecar (none does yet), reserves them through `hosted_uploads.reserve` first and gives them back through `hosted_uploads.release` once written, so the volume keeps its free-space floor (`MIN_HOSTED_FREE_BYTES`). [More](./CONVENTIONS.md#hosted-uploads-reserve-room-as-their-body-arrives).
- **A hosted upload is deleted when its session's list drops it or its retention ends** (`hosted_retention.py`, `HOSTED_UPLOAD_RETENTION_HOURS`), so an instance may point at a report that is gone: a route that reads one answers 404, never 500. Only a path `removable_upload` accepts is deleted, through `report_removal.py`, which the local delete routes share; don't add a second `rmtree`. Save a new kind of hosted upload under a name `_upload_prefix` begins and add it to `_UPLOAD_KINDS`, or it is never removed. [More](./CONVENTIONS.md#hosted-uploads-are-removed).

### Toolchain and package management

- **pnpm** is the only supported frontend package manager (`engines.pnpm >= 11`). Don't `npm install` or `yarn add`.
- **Husky** runs the pre-commit hook (`.husky/pre-commit`): lint-staged, then `scripts/cycode-precommit.sh`, an opt-in Cycode scan that never blocks contributors who haven't set it up. Don't point `core.hooksPath` elsewhere (that silently disables Husky), and don't call `pnpm exec` from the hook. Setup and rationale: [CONVENTIONS.md → Husky runs the pre-commit hook](./CONVENTIONS.md#husky-runs-the-pre-commit-hook).
- The Node version is pinned via **`.nvmrc`**. Use `nvm use` from the repo root; `corepack` handles pnpm shimming automatically on Node 16+.
- **`@blueprintjs/core`, `select` and `table` are pinned to `~` ranges and move together.** `select` and `table` depend on core themselves, so bumping one alone can install a second copy of core. A Blueprint minor bump means re-checking the token overrides and configured maps against the style guide; `tests/blueprintThemeStyles.spec.ts` fails until it is updated.

### Database schema changes

- New columns on existing tables go via **Alembic migrations**, not ad-hoc `ALTER TABLE`. The app declares `alembic` in `pyproject.toml` and runs migrations on startup.
- When adding a column referenced by ORM models, declare it `nullable=True` (or with a default) so existing databases don't break before migrations apply.

### State management (Jotai)

- Shared atoms live under **`src/store/`**, end with the `Atom` suffix (`activeProfilerReportAtom`), and are declared in **`src/store/app.ts`** under the section comment matching their feature area. Components and hooks consume atoms — they never declare one inline. An atom co-located elsewhere to break a circular import (e.g. `store/fileTransferRegistry.ts`) is **re-exported from `app.ts`**, and call sites import from `app.ts` — the co-located module is an implementation detail, not a second public API.
- Prefer **`useAtomValue`** for read-only consumers and **`useSetAtom`** for write-only consumers; use **`useAtom`** when a component both reads and writes the same atom. Don't subscribe via `useAtom` if you only need one half of the tuple.
- Use **`atomWithStorage`** from `jotai/utils` for user-preference flags that need to survive reloads — never reach for `localStorage` directly.
- **Key persisted data by a shared identity helper, not by a display name.** Storage keys, React list keys, and `isSame*` comparisons all derive from one exported helper (e.g. **`remoteConnectionKey`**, `src/functions/remoteConnection.ts`) so the key and the equality check can't disagree — names aren't unique. Changing a key's shape is a migration: add a read fallback for the old shape. See [CONVENTIONS.md](./CONVENTIONS.md#key-persisted-data-by-a-shared-identity-helper-not-by-a-display-name).

### Network layer

- **Use `axiosInstance` (`src/libs/axiosInstance.ts`) for every HTTP request; never `axios.get/post/put/delete/patch/head` at a call site.** The shared instance carries the request interceptor that injects `instanceId` and the response interceptor that retries the operations endpoint when a large payload comes back as a string — bypassing it loses both. Importing *types and helpers* from `axios` (`AxiosError`, `HttpStatusCode`, `AxiosProgressEvent`, `axios.isAxiosError`) at a call site is fine and idiomatic.
- **Cross-cutting retries belong in the interceptor, not in a `queryFn`.** Extend the interceptor so every consumer of the endpoint benefits.
- **One module-scope `socket`** in `src/libs/SocketProvider.tsx` — StrictMode remounts would otherwise double the listeners. Pair every `socket.on(name)` with a matching `socket.off(name)` in the effect cleanup, in the same change; don't add a second `io(...)` anywhere.
- Two documented exceptions compose their URL by hand because neither goes through axios: the socket connection URL, and the unload beacon in `recordEvent.ts`. Both are described in [CONVENTIONS.md](./CONVENTIONS.md#network-layer) — don't add a third without the same treatment.

### Data fetching (React Query)

- Type every hook as **`useQuery<Data, AxiosError>`** — don't let the error parameter fall back to `unknown`. Call sites depend on `AxiosError` shape (e.g. `error?.status === HttpStatusCode.UnprocessableEntity`).
- Query keys are tuples of `['kebab-string-name', ...reactiveDeps]` (e.g. `['fetch-all-buffers', bufferType, activeProfilerReport?.path]`). Report-bound queries use `staleTime: Infinity`. Keys that need invalidation from another module are exported as `*_QUERY_KEY` constants.
- Report-bound query keys must include the active report's identity — typically **`activeProfilerReport?.path`** or **`activePerformanceReport?.path`** — because operation ids reset per report, so a key without it serves stale payloads across reports. See #1674.
- **A report switch drops only the side that changed, before activating, and not on a failed upload (one into the active report's own folder is `refreshReportCaches` in place, plus `refreshLocalComparisonReport` for a comparison of that name):** call `dropReportCaches(queryClient, ReportKind.PROFILER | ReportKind.PERFORMANCE)`, with `{ keepComparisons: true }` on a local performance list pick. A new report-bound key adds its name to `src/definitions/ReportQueryKeys.ts` and to its side's set there. A whole-report payload also joins `WHOLE_REPORT_QUERY_KEYS` (`src/functions/reportQueryLifetimes.ts`, 30 s `gcTime`); a whole payload on neither side, such as an MLIR graph, joins `STANDALONE_PAYLOAD_QUERY_KEYS` there instead. See [CONVENTIONS.md](./CONVENTIONS.md#report-bound-caches-are-dropped-by-side) and #2458.
- **Anything deciding whether two reports describe the same run reads `useLinkedPerformanceReport()`, never `usePerformanceReport()`.** The latter keys on the performance tab's view filters, so a view toggle would move the answer; the former pins them. Build both keys through `performanceReportQueryKey.ts` rather than assembling a key inline. See #1812.
- **A derived value read by several hooks *and* by one component instance per virtualised row goes through `memoiseLatest`, not `useMemo`.** Row fanout is what makes the trade pay; a value with few consumers and no per-row reader stays on `useMemo`, unless it is a whole-report pass behind a component that unmounts often (`getRunAllocations`, behind a tab), which also resets once the client no longer holds one of its source payloads (evicted, reset or refetched). Every argument must come from a source all consumers share (a query result, not a per-caller `useMemo`), results are shared so treat them as immutable, and drop a report's queries through `dropReportCaches`, which resets the caches with them, never a bare `removeQueries` / `clear()`. Why each constraint: [CONVENTIONS.md](./CONVENTIONS.md#share-derived-values-with-memoiselatest-not-usememo).

### Errors and toasts

- Funnel error-string extraction through **`getResponseError(error, fallback?)`** (`src/functions/getResponseError.ts`). Don't reach into `error.response.data.error` ad-hoc — the helper handles AxiosError, Error, and string fallbacks consistently.
- Emit toasts via **`createToastNotification(message, fileName, ToastType.X)`** (`src/functions/createToastNotification.tsx`; `ToastType` lives in `src/definitions/ToastType.ts`); the same module exports **`createToast`** and **`dismissToast`** for a custom body or a toast you must dismiss later. Only that module may import `toast` from `react-toastify` — `no-restricted-imports` enforces it. [Signatures and the `<ToastContainer>` rule](./CONVENTIONS.md#emit-toasts-via-createtoastnotification).
- A focused buffer's toast goes with it: **`useBufferFocusDismissal`** (`src/hooks/useBufferFocusDismissal.ts`) dismisses both on a click pressed and released on nothing that handles it. On a page that calls it, a new clickable surface must be a semantic control or role, or carry **`KEEPS_BUFFER_FOCUS_CLASS`** (`src/definitions/BufferFocus.ts`); otherwise every click on it dismisses the focus. [The rule, and when to mark a surface](./CONVENTIONS.md#a-click-on-nothing-that-handles-it-dismisses-a-focused-buffer).

### Event logging (frontend)

`src/functions/recordEvent.ts` posts events to `POST /api/event-log/events`. Local installs use one fixed log; `SERVER_MODE` uses server-derived per-session logs under `/data/usage`. The invariants a reader cannot infer from the code alone are detailed, with the caps table and the route's deliberate decorator stack, in [CONVENTIONS.md](./CONVENTIONS.md#event-logging-frontend):

- **`event_logging.py` owns the vocabulary; `src/definitions/EventLogEvent.ts` is a copy.** Keep them in sync; `test_event_logging_frontend_parity.py` enforces the contract.
- **`docs/src/event-logging.md` is the user-facing copy of the event schema.** Every new event must name the Q1–Q5 decision from #1819 that it informs; update the documentation in the same commit. `test_event_logging_docs_parity.py` enforces the contract.
- **A new event, field or vocabulary member changes the exported usage metrics, which need a privacy re-review.** `_PRIVACY_REVIEWED_ATTRIBUTES` in `tests/test_usage_collection.py` pins the exported shape literally, so the schema change fails until that literal is edited too; flag the edit for privacy review rather than only updating it.
- **`MAX_BUFFERED_EVENTS` must equal `MAX_EVENT_LOG_BATCH_EVENTS`**, which bounds write atomicity rather than merely an HTTP body.
- **The unload beacon must send a `Blob` typed `application/json`** — that content type is what keeps the request non-simple, and a bare-string beacon goes as `text/plain` and is refused.
- **Failures are silent and batches are never re-buffered.** The only diagnostic is a `console.warn` under `import.meta.env.DEV` carrying the status, never a response body.
- **Hosted log identity comes only from the signed Flask session.** Never accept it from `instanceId`, request parameters, or event data; it stays in the path and is not exported.
- **Hosted admission is bounded at three layers:** startup requires a non-default `SECRET_KEY` above a minimum length (a floor, not a strength check — see #2002; declared in `startup_requirements.py`, see [Startup requirements](./CONVENTIONS.md#startup-requirements) before changing it), cross-worker reservation caps and rate-limits new log files, and per-log batch rates are bounded in each worker. Deployment retention and edge limits remain part of the hosted contract.

### File organization and modules

- **`src/definitions/`** holds *primitives*: enums, route/endpoint maps, plot/colour configs, plain interfaces. **`src/model/`** holds richer domain types — usually API response shapes, sometimes classes with methods. If it mirrors a backend response, it's a model. The split applies everywhere; a few modules keep the same basename on both sides (`PerfTable.ts`, `RemoteConnection.ts`, `MlirServer.ts`, `ReportLinks.ts`) — the config half in `definitions/`, the record half in `model/`.
- **`src/routes/`** holds page components and React Router wiring (`routeObjectList.tsx`). Path *strings* stay in `definitions/Routes.ts` (`ROUTES`); route *config* and page modules live under `routes/`.
- **New routes add an entry to `routeObjectList`** — `main.tsx` consumes that list and nothing else, so don't hardcode routes into `createBrowserRouter` separately. `stripFirstSlash` bridges `ROUTES`' absolute paths to React Router's relative children. A page that needs an active report says so in its `NAVIGATION_ITEMS` entry's `requirement`; `RouteRequirements` is derived from it, never hand-edited — [read more](./CONVENTIONS.md#frontend-route-definitions-go-through-routeobjectlist).
- **Page titles go through `react-helmet-async`:** `Layout.tsx` declares `titleTemplate='%s | TT-NN Visualizer'` once and each route mounts its own `<Helmet title='…' />`. `HelmetProvider` is mounted once in `src/main.tsx` — don't add a second provider or override the template per page.
- URL endpoints are centralized in the **`Endpoints` enum** (`src/definitions/Endpoints.ts`); routes in the **`ROUTES` frozen const** (`src/definitions/Routes.ts`). Never inline a URL string in a component.
- Test IDs are centralized in **`TEST_IDS`** (`src/definitions/TestIds.ts`, `Object.freeze`'d) and referenced from both component `data-testid` attributes and test queries. No hardcoded test-id strings.
- General value formatters (`toReadableShape`, `formatDuration`, `stripEnum`, etc.) live in **`src/functions/formatting.ts`**. Add new pure formatters there instead of redefining ad-hoc helpers inside feature modules.

### Naming

- Function-name prefixes carry meaning. Match them when you add new functions:

  | Prefix | Purpose |
  |---|---|
  | `use*` | React hook (must follow rules of hooks) |
  | `handle*` | Event handler bound to a UI event |
  | `get*` | Pure accessor or formatter |
  | `is*`, `has*` | Boolean predicate |
  | `fetch*` | Async axios wrapper returning `Promise<T>` |
  | `with*` | A copy of its input with a field added or replaced; also a wrapper that runs a callback inside some state, like `withActivatingReport` |

- **Prefer named constants over magic strings or numbers.** Promote semantic literals — user-visible copy, status keys, thresholds, durations, retry counts, storage keys — to **`SCREAMING_SNAKE_CASE`** at module scope; `const` for module-private, exported from `src/definitions/` when shared. The bar is "could a reviewer guess *why* this value, not just *what*?". Self-evident arithmetic and one-shot constructor arguments stay inline. Colour and shared layout literals follow the stricter [CSS / SCSS](#css--scss) rules instead. Worked examples: [CONVENTIONS.md](./CONVENTIONS.md#prefer-named-constants-over-magic-strings-or-numbers).
- **Prefer an enum when constants belong to a related set** — status values, mode kinds, error codes, toast types — declared in `src/definitions/` (or the owning module) rather than a bag of independent consts. **String-valued** when the value crosses a serialisation boundary (JSON, URL params, storage keys, backend comparisons); numeric only for purely internal sets. Every call site uses the member, never the underlying literal. **Members are `SCREAMING_SNAKE_CASE`** — older PascalCase enums exist, new code doesn't copy them. Rationale: [CONVENTIONS.md](./CONVENTIONS.md#prefer-an-enum-for-a-related-set-of-constants).
- **Name `Map`/`Record` accumulators after the relation they encode** — pattern `valueByKey` (`deviceTimeByOpId`, `aggregatesByOpId`, `operationNamesById`). Don't use bare `map`, `obj`, or `result` outside a trivially short scope.
- Backend module-private helpers prefix with a single underscore (e.g. `_file_path_from_stack_source_request`), **including helpers in test modules**. Pytest fixtures are the exception — pytest resolves them by name from the test signature, so they stay unprefixed, as do `unittest` lifecycle methods (`setUp`, `tearDownClass`).

### Backend conventions

- Module-level logger: **`logger = logging.getLogger(__name__)`** at the top of every backend module that logs. Use `logger.info/warning/error/exception`, never `print`. Prefer `logger.exception(...)` inside an `except` branch over `logger.error(str(e))` — it captures the stack trace.
- **One module-scope `api = Blueprint("api", __name__)`** in `views.py`, mounted at `{BASE_PATH}api`, so route definitions use bare paths (`/operations`, not `/api/operations`). Don't add a second blueprint sharing the same prefix — that creates silent registration-order bugs. Cross-route helpers stay in `views.py` with a leading underscore.
- Prefer **`Response(orjson.dumps(payload), mimetype="application/json")`** for read-mostly endpoints: much faster than `jsonify`'s stdlib `json`, handles `bytes`/`datetime`/`Enum`, and supports **`orjson.Fragment(...)`** for splicing already-serialised JSON (how `serializers.py` streams `captured_graph` without a parse/re-dump round trip). `jsonify` is still fine for tiny payloads — don't mix the two inside one endpoint.
- View decorator stack order: **`@api.route → @with_instance → @timer`**. Use **`@local_only`** to gate endpoints that must refuse `SERVER_MODE` (uploads, local-only flows); it returns 403 automatically.
- Raise the **domain exceptions in `exceptions.py`** rather than `raise Exception("...")` — there's an existing class for almost every case (`RemoteConnectionException`, `AuthenticationFailedException`, `DataFormatError`, `UploadHoldsUnfinishedWrite`, `UploadStorageFull`, `InvalidReportPath`, `InvalidProfilerPath`, `DatabaseFileNotFoundException`, `ReportDatabaseNeedsRecovery`, `RemoteFileReadException`).
- Error responses go through the helpers in `backend/ttnn_visualizer/exceptions.py`: **`response_bad_request / response_not_found / response_forbidden / response_not_acceptable / response_unprocessable_entity / response_insufficient_storage / response_internal_server_error`**. Don't hand-roll `jsonify({...}), 400`. Code with no app context, such as WSGI middleware, serialises **`error_payload`** instead. Use **`StatusMessage`** (Pydantic) when the response needs to carry a `ConnectionTestStates` status alongside the message (uploads, sync, connection-test endpoints).
- **A remote host's file listing is untrusted.** Every listed path goes through `_local_destination` (`sftp_operations.py`) before it names a local file, and an sftp batch is written only by `sftp_get_batch` (`remote_command.py`), never with `remote_arg`: sftp does not parse its batch as a shell does. Read the listing and send the batch as UTF-8, never in the locale's encoding. [More](./CONVENTIONS.md#a-remote-hosts-file-names-are-untrusted).
- **A remote host also decides how much a command writes:** a new call that reads a remote command's output goes through `run_bounded` (`bounded_subprocess.py`), as `SSHClient.execute_command` does, not `subprocess.run(capture_output=True)`. It raises `OutputLimitExceeded`, which `execute_command` turns into an `SSHException`. The older captures in `sftp_operations.py`, the `scp` call in `ssh_client.py` and `ssh-keyscan` in `known_hosts.py` are not yet moved: don't copy them. [More](./CONVENTIONS.md#a-remote-hosts-file-names-are-untrusted).
- **Every response is `nosniff`, and an `api` response that sets no `Cache-Control` is `no-store`** (`_harden_responses`, `app.py`): a route that wants a response cached sets its own policy, as the performance report does. A route need not set `nosniff` itself; the NPE routes in `views.py` restate it for a scanner that reads only the route. [More](./CONVENTIONS.md#no-response-may-be-sniffed-and-an-api-answer-is-not-stored).
- **Under `SERVER_MODE` a socket joins only an instance its session owns** (`session_owns_hosted_instance`, `decorators.py`): holding an instance ID is not enough to listen to its room. [More](./CONVENTIONS.md#a-hosted-socket-joins-only-its-own-sessions-instance).
- Env-var booleans go through **`_parse_env_bool("FOO", False)`** in `settings.py`, or **`str_to_bool`** elsewhere (query params, `devtools/`) — never `bool(os.getenv(...))`, which is truthy for `"false"`. **`parse_bool` owns the vocabulary** (`true`/`1`/`false`/`0` only); never re-declare those tokens at a call site, and treat widening the set as a change to the SPA's `isFlagEnabled` and the perf-report query params too.
- **`settings.py` has traps worth reading before you touch it** — all of them in [CONVENTIONS.md](./CONVENTIONS.md#env-var-booleans-go-through-_parse_env_bool--str_to_bool). In short: `SERVER_MODE` is in `_STRICT_BOOLEANS` and *refuses to start* on a value it can't read; the `DEBUG` attribute (Flask debug mode) is fed by `FLASK_DEBUG` via `_ENV_ALIASES` and forced off under `SERVER_MODE`, while a bare `DEBUG` variable is a separate development knob; `override_with_env_variables` skips everything in `_ENV_OVERRIDE_SKIP`, so put new derivations in `recompute_derived_settings()`, not at a call site; and `USAGE_RECORDING_DISABLED` is an opt-out where unset/`false`/`0` records, `true`/`1` disables, and an unrecognised value disables with an adjacent startup warning (`_record_launch`, `app.py`) — don't "fix" it back to `str_to_bool`.
- **Adding a setting means classifying it twice**, and a test fails until you do each: into `_OVERRIDABLE_SETTINGS` or one of the skip sets, and — if overridable — as pinned or inherited for the test fixtures. See #1869. A **descriptor-backed** setting is classified *once instead of either of those*, into `_ENV_NAME_UNREAD` (its own name configures nothing, so setting it warns) or the test-local `_SELF_READING_DESCRIPTORS` (it reads its own variable, so silence is correct); `test_the_descriptor_inventory_is_pinned` fails until you do. Don't also list it in `_OVERRIDABLE_SETTINGS` or a skip set — `test_the_settings_inventory_is_pinned` builds its expectation from the non-descriptors and asserts set equality, so a descriptor named there fails it. See #1921.
- **A hosted read of captured graphs is measured, in bytes and rows, before it reads any:** a route that reads them calls `_hosted_graph_refusal` (or `_hosted_graph_refusal_message`, where it keeps its refusals) with the filters its read uses and joins `_ROUTES` in `tests/views/test_hosted_captured_graph_cap.py`, whose URL-map sweep fails on a route that skips the guard; the memory report upload refuses a report such a read would. [More](./CONVENTIONS.md#hosted-reads-of-captured-graphs-are-measured-first).
