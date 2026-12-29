<!--
SPDX-License-Identifier: Apache-2.0

SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
-->

# Code style and conventions (full reference)

Companion to [`AGENTS.md`](./AGENTS.md). `AGENTS.md` states each convention in one line; this document expands every rule with **rationale, file/line examples, and counter-examples**.

> **Maintenance contract.** When you discover or introduce a convention worth codifying, add it to **both** files — `AGENTS.md` gets the one-liner so agents/contributors scanning the entry point catch it; this doc gets the detail so reviewers and humans can dig in. Don't add a rule to one without the other.

## Table of contents

- [SPDX headers](#spdx-headers)
- [Comments](#comments)
- [TypeScript](#typescript)
- [CSS / SCSS](#css--scss)
- [State management (Jotai)](#state-management-jotai)
- [Network layer](#network-layer)
- [Data fetching (React Query)](#data-fetching-react-query)
- [Errors and toasts](#errors-and-toasts)
- [Event logging (frontend)](#event-logging-frontend)
- [File organization and modules](#file-organization-and-modules)
- [Routing and page metadata](#routing-and-page-metadata)
- [Naming](#naming)
- [Lint discipline](#lint-discipline)
- [Testing](#testing)
- [Canvas and rendering performance](#canvas-and-rendering-performance)
- [Frontend data integrity](#frontend-data-integrity)
- [Agent-facing tools](#agent-facing-tools)
- [Trust boundaries](#trust-boundaries)
- [Upload security](#upload-security)
- [Toolchain and package management](#toolchain-and-package-management)
- [Database schema changes](#database-schema-changes)
- [Backend conventions](#backend-conventions)
- [Startup requirements](#startup-requirements)
- [Known inconsistencies](#known-inconsistencies)

---

## SPDX headers

### Every source file carries an SPDX header in the project format

`pnpm lint:spdx` (`scripts/check-spdx.mjs`) validates `.js`, `.ts`, `.jsx`, `.tsx`, `.mjs`, `.scss`, `.xml`, and `.py` files for a header comment; `package.json` is a separate single-file check on its `license` + `author` fields. Everything else (markdown, YAML, TOML, other JSON) is skipped. Missing or malformed headers on covered files fail CI.

The brand string is **`Tenstorrent AI ULC`** and the licence is **`Apache-2.0`**. Two accepted comment styles, keyed on file extension:

```ts
// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
```

```python
# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
```

### The year is the file's creation year, not the edit year

New files take the current year. Don't bump the year when editing existing files.

---

## Comments

### Comments must explain *why*, not *what*

**Rationale.** Code already says what it does. Comments earn their keep by surfacing intent, trade-offs, or non-obvious constraints. Narration creates maintenance debt: when the code changes, narration goes stale and starts lying.

**Good.** The comment surfaces a constraint not visible from the code:

`src/hooks/useAPI.tsx`

```tsx
 * Mutates the passed array in place for performance — these arrays can be
 * very large and are consumed immediately by the hooks below.
 */
```

**Don't.** Comments that restate the code:

```ts
// Increment counter
counter++;

// Return the result
return result;
```

### Preserve placeholder `//` lines in literals

Some array/object literals have empty `//` lines deliberately inserted between elements to prevent auto-formatters (Prettier in particular) from collapsing the literal onto a single line. They look pointless — they're not. Don't strip them.

```ts
const items = [
    'a', //
    'b', //
    'c', //
];
```

### Stale comments are bugs

If you change behaviour, update or delete the comment. Reviewers will flag stale comments as blockers.

---

## TypeScript

### Prefer named enums over string-literal unions when the union has semantic meaning

```ts
enum NodeRelation {
    Input = 'input',
    Output = 'output',
}
```

Declared in `src/definitions/NodeRelation.ts` after refactoring from `'input' | 'output' | null`. Enums are searchable, autocompletable, and rename-safe. **One-off booleans/flags** (`'asc' | 'desc'` on a single call site) don't need promotion to enums.

### Spell out generic type parameters on third-party containers

```ts
const dataset = new DataSet<OperationNode>(initial);
const cache = new Map<string, Buffer>();
```

When using `DataSet<T>` from `vis-data` (paired with `Edge`/`Node`/`Network` from `vis-network` — see `src/components/operation-details/DeviceOperationsGraphComponent.tsx`), `Map<K, V>`, or a similar container, write the type parameter. Letting inference quietly widen to `any`/`unknown` is the single most common source of latent typing bugs we hit.

### Respect `react-hooks/exhaustive-deps`

If you genuinely need to omit a dependency, leave a one-line comment explaining why the missing dep is stable enough to skip:

```ts
useEffect(() => {
    // networkRef is set once on mount and never reassigned
    networkRef.current?.fit();
    // eslint-disable-next-line react-hooks/exhaustive-deps
}, []);
```

### `interface ComponentNameProps` for component props

Default to `interface` for component props, declared immediately above the component. The `Props` suffix is required.

```tsx
interface SearchFieldProps {
    placeholder: string;
    onSearch: (term: string) => void;
}

export default function SearchField({ placeholder, onSearch }: SearchFieldProps) { … }
```

### Default-export the primary component; named extras are fine

Primary React UI in `src/components` and route pages in `src/routes` **default-export** the main component. That is the existing tree, not a migration target: most component `.tsx` files already do `export default function SearchField`, `const Foo = …; export default Foo;`, or `export default memo(Foo)`.

Named co-exports on the same module are expected — types, constants, small subcomponents. `ToastTensorMessage` default-exports the toast body and named-exports `ToastDeselectButton`; `Collapsible` named-exports `COLLAPSIBLE_EMPTY_CLASS` beside the default.

Do **not** add a default export to a module that is already a named surface. `useAPI.tsx`, `formatting.ts`, and `routeObjectList.tsx` stay named-only. A handful of component helpers (`OperationLinks.tsx`, `MemoryLegendElement.tsx`, and similar) are named-only today; leave them. New primary widgets follow default export.

Hooks and `src/functions` are mixed on purpose. A module whose public surface has one primary helper or hook may default-export it, with named extras alongside (`getServerConfig`, `createToastNotification`); a module of peer symbols stays **named**. A single-export helper may also default-export (`memoiseLatest`). `import/prefer-default-export` is off in `eslint.config.cjs` so that split stays legal — do not turn it on.

Do not convert a file's export style when editing it for another reason.

The `SocketProvider` snippet in the next subsection is a `src/libs` provider and is named on purpose. It is not a `src/components` widget; do not read it as an exception to default-exporting primary UI.

### Don't use `React.FC` / `FC` for component typing

`React.FC` is deprecated by the React team and the codebase has standardised on typing props on the function signature instead. ESLint bans `FC`, `React.FC`, `FunctionComponent`, and `React.FunctionComponent` via `no-restricted-syntax` in `eslint.config.cjs`.

```tsx
interface SocketProviderProps {
    children: ReactNode;
}

export const SocketProvider = ({ children }: SocketProviderProps) => { … };

// Don't
const SocketProvider: React.FC<SocketProviderProps> = ({ children }) => { … };
```

Components that accept element children declare `children: ReactNode` (or `children?: ReactNode`) on `*Props` — don't wrap the interface in `PropsWithChildren` just to satisfy `React.FC`. Reserve `type` for unions, generic-constrained mappings, and `Omit`/`Pick` derivations:

```ts
type ToastVariant = 'info' | 'success' | 'warning' | 'error';
type PartialBuffer = Omit<Buffer, 'pages'> & { pageCount: number };
```

### Prefer `null` over `undefined` for intentional absence

Use **`null`** when you mean “no value yet” or “cleared” in values you own: React state, refs you initialise, return types from helpers, and fields that round-trip through JSON (JSON has `null`, not `undefined`). Prefer `T | null` and default to `null` rather than mixing `| null | undefined` without reason.

**Don't fight the platform.** Optional properties (`prop?: string`), rest/spread omissions, and many library types still use `undefined` — that is fine. Do not coerce every `undefined` from `axios` or the DOM into `null` at boundaries unless it removes real confusion.

---

## CSS / SCSS

### No hex literals in TS/TSX

**Rationale.** Hardcoded colours can't be themed, can't be reused across components without copy-paste, and drift over time.

**The flow:**

1. Define the CSS custom property in `src/scss/_base.scss`:

   ```scss
   --graph-focused-node: #f6bc42;
   ```

2. Expose it via `GRAPH_COLORS` in `src/definitions/GraphColors.ts` using the `cssVar()` helper:

   ```ts
   export const GRAPH_COLORS = {
       focusedNode: cssVar('--graph-focused-node'),
       // …
   };
   ```

3. Import from `GRAPH_COLORS` in components — never literal `'#f6bc42'`.

#### Read on use when the value is needed before the stylesheet is guaranteed to have applied

`GRAPH_COLORS` is an object literal, so its `cssVar()` calls resolve **once, when the module is first evaluated** — not when a property is first read. Every later reader gets whatever the stylesheet declared at that moment, so a module evaluated before the stylesheet applies captures empty strings for good.

Where that risk is real, expose a **getter** instead of a property and keep everything else about the flow — `getPerfChartChrome()` in `src/definitions/PlotConfigurations.ts` is the reference, and `getL1PeakColours()` in `src/definitions/L1PeakDecomposition.ts` follows it: the properties still live in `_base.scss`, components still never see a literal, but each call re-reads.

```ts
export const getPerfChartChrome = (): PerfChartChrome => ({
    line: cssVar('--perf-chart-line'),
    // …
});
```

**This is one rule with two shapes, not two competing mechanisms, and there is no third shape.** The object and the getters share the whole flow and differ only in when the read happens. Prefer `GRAPH_COLORS` by default. What makes reading at load safe is `src/main.tsx` importing `./index.scss` before any app module, so a module reached only through the app tree from `main.tsx` may read at load. A module that can also be evaluated outside that tree — imported directly by a test, a worker or a script — takes a getter, and its docstring says where. `tests/PlotConfigurations.spec.ts` is the case in point: it sets the properties on `:root` and calls `getPerfChartChrome()`, where a test that renders `GRAPH_COLORS` has to mock the module instead. The repeat `getComputedStyle` read is not free, so call a getter once per mount, not per render or per element — for example, resolve it in a `useMemo` with an empty dependency list. Settled in #1911.

Either shape fails the same way: `cssVar` returns `''` for a property nobody declared, with no error, so a rename in a stylesheet leaves a graph drawn in no colour. `tests/cssCustomProperties.spec.ts` checks that every name `src/` passes to `cssVar` is declared under `src/scss/`, which means `cssVar` may only be called with a quoted literal name: a computed argument, a reference passed as a value or an aliased import fails it, naming the line. Its header says what it does not check.

### Same rule for magic layout numbers

If a pixel value, threshold, or duration is used in more than one place, promote it to an SCSS variable or CSS custom property. One-off literals at a single call site are fine.

### `@use`, not `@import`; namespace what needs disambiguation

**Rationale.** Sass deprecated `@import` and the codebase has already migrated. `@use` requires explicit handling of name collisions; the convention is `as *` for tokens we want ergonomic at call sites (colour variables, `$tt-grey-2`) and a short namespace for everything else (`variables.$base-font`).

`src/scss/_base.scss`

```scss
@use 'definitions/colours' as *;
@use 'definitions/variables' as variables;
```

### SCSS file naming mirrors Sass partial conventions; component sheets are PascalCase

- **Partials** (intended to be `@use`d, never compiled standalone) carry a leading underscore: `_base.scss`, `_common.scss`, `_layout.scss`, `_blueprintjs.scss`. All live in `src/scss/`.
- **Component stylesheets** in `src/scss/components/` are **PascalCase** matching their owning React component: `LoadingSpinner.scss`, `MainNavigation.scss`, `OperationDetailsComponent.scss`. No leading underscore — these are compiled top-level when their component imports them.
- **Definition partials** (`src/scss/definitions/_colours.scss`, `_variables.scss`) carry the leading underscore.
- **Mixin partials** (`src/scss/mixins/_perfReportColours.scss`, `_scrollShade.scss`) carry the leading underscore.

Don't mix the two: a new component stylesheet doesn't need an underscore, and a new shared partial does.

### Prefer app-owned classnames over direct Blueprint selector overrides

In component stylesheets, prefer styling classes we own (for example wrapper or element classes) rather than targeting Blueprint internals like `.bp6-menu-item`, `.bp6-button`, etc.

- Preferred: add a project classname in TSX and style that classname.
- Avoid by default in new or touched component-local SCSS: direct `.bp6-*` overrides.
- Exception: global Blueprint theming/normalisation in `src/scss/_blueprintjs.scss` when there is no stable app-owned hook.

This keeps styles resilient to Blueprint markup changes and avoids cross-component side effects.

### Blueprint theming

Blueprint 6.7+ draws most colours from its `--bp-*` design tokens and derives the other shades from them with `oklch(from …)` and `color-mix(…)`. `src/scss/_blueprintjs.scss` themes it in this order:

1. **Configuration** — the `@use '@blueprintjs/core/src/blueprint.scss' with (…)` block. It sets what Blueprint still reads from Sass (switch and checkbox colours, progress bars, links, intent text and icons, the navbar, dark elevation shadows) and a few of Blueprint's token-era colour maps where the derived colour is wrong for our palette: minimal and outlined button text and tints, and tags. A configured map replaces Blueprint's whole map, so restate every intent.
2. **Tokens** — `--bp-intent-*` from our palette, declared on `:root`, and dark `--bp-surface-*` / `--bp-typography-*` overrides on `.bp6-dark`. Each goes on the selector Blueprint declares it on: an intent token set only on `.bp6-dark` would leave the `:root` tokens Blueprint derives from it unchanged, and a dark token set on `:root` loses to Blueprint's `.bp6-dark` declaration. Both blocks follow the `@use`, so they also beat Blueprint's `@supports` redeclarations.
3. **App deviations** — selector overrides at the end of the file, each with the reason it is needed.

Prefer a token to a map, and a map to a selector. The primary token is `$tt-purple-shade`, which solid buttons and tags need; text and outlines that need the light `$tt-purple` get it from the configured maps.

Since the 6.21 upgrade, Blueprint derives many shades with relative colour syntax and no fallback (inputs, tags, cards, sections, form helper text and more), so the app needs Firefox 128+, Chrome 119+ or Safari 16.4+. Nothing in the toolchain enforces this: Vite's CSS target follows `build.target` (`es2022`) rather than `browserslist`, so a build succeeds and older browsers render those colours wrongly.

One override is not a public token: `--bp6-button-warning-rest`, Blueprint's private warning button fill, which it marks as temporary. It is the most likely to break on an upgrade; the spec fails if Blueprint stops reading it.

The Blueprint packages are pinned to `~` ranges and upgraded together. On a minor bump, compare `/styleguide` before and after, re-check the overrides, and update the version in `tests/blueprintThemeStyles.spec.ts`, which pins the token values and overrides and fails until you do.

### Stylesheet imports go through the `styles/` alias

The `styles/` alias is wired up in three places that must stay in sync — `paths` in `tsconfig.json` (ESLint's `import/*` rules, through the TypeScript import resolver; `tsc` doesn't resolve side-effect imports), `resolve.alias` in `vite.config.ts` (build, dev server and Vitest), and the Sass importer in `tests/helpers/compiledStylesheets.ts` (stylesheet tests). `vitest.config.ts` inherits Vite's aliases through `mergeConfig`, so don't redefine them under `test.alias`; nor add an `import/resolver.alias` entry to `eslint.config.cjs`. Relative paths still resolve, but they drift when files move and look noisy in long import blocks.

`src/components/SearchField.tsx`

```tsx
import { IconNames } from '@blueprintjs/icons';
import 'styles/components/SearchField.scss';
import classNames from 'classnames';
```

The alias resolves `styles/` to `src/scss/` so the path inside the import maps 1:1 to the path under `src/scss/`. New stylesheets go under `src/scss/components/MyComponent.scss` and are imported as `'styles/components/MyComponent.scss'`. Prefer this form over relative `../scss/...` imports so paths stay stable when files move.

---

## State management (Jotai)

### Shared atoms live under `src/store/`

Prefer declaring atoms in **`src/store/app.ts`**, organized into commented sections (`// App state`, `// Reports`, `// Operations route`, etc.) — add new atoms to the section that matches their feature area. **Components don't declare module-scope atoms.** If you need component-local state, use `useState`.

When atoms must be co-located with mutators in another `store/` module (e.g. `store/fileTransferRegistry.ts`, to avoid a circular import with `app.ts`), still **re-export the atoms and mutators from `app.ts`**. Call sites **import from `app.ts`**, not from the co-located module — that file exists only to break the cycle; it is not a second public API. The only legitimate direct importers are the co-located module's own unit test and any test that has to `vi.mock` its real specifier.

### Atom names end with `Atom`

Every shared atom export follows this:

`src/store/app.ts`

```ts
export const activeProfilerReportAtom = atom<ReportFolder | null>(null);
export const operationRangeAtom = atom<NumberRange | null>(null);
export const selectedOperationRangeAtom = atom<NumberRange | null>(null);
export const performanceReportLocationAtom = atom<ReportLocation | null>(null);
export const activePerformanceReportAtom = atom<ReportFolder | null>(null);
export const performanceRangeAtom = atom<NumberRange | null>(null);
export const selectedPerformanceRangeAtom = atom<NumberRange | null>(null);
export const activeNpeOpTraceAtom = atom<string | null>(null);
export const activeMlirJsonAtom = atom<string | null>(null);
```

The suffix makes atoms grep-friendly and visually distinct from plain values at call sites.

### Prefer `useAtomValue` for read-only consumers

If a component reads an atom but never sets it, use `useAtomValue` — don't destructure off `useAtom` and ignore the setter. It documents intent and avoids over-subscription in larger trees.

### Prefer `useSetAtom` for write-only consumers

If a component only dispatches updates to an atom and never reads its value, use **`useSetAtom`** — don't write `const [, setX] = useAtom(xAtom)` or destructure a tuple you only use for the setter. Same benefits as `useAtomValue`: intent is obvious and you avoid subscribing the component to value changes it never reads.

```ts
import { useAtomValue, useSetAtom, useAtom } from 'jotai';

const activeReport = useAtomValue(activeProfilerReportAtom);  // read-only
const setActive = useSetAtom(activeProfilerReportAtom);        // write-only
const [report, setReport] = useAtom(activeProfilerReportAtom); // read+write
```

### Use `atomWithStorage` for persistent user preferences

UI toggles and view preferences that should survive a reload go through `atomWithStorage`, not raw `localStorage`/`sessionStorage`. Examples currently in the store:

`src/store/app.ts`

```ts
export const showHexAtom = atomWithStorage('showHex', false); // Used in Buffers and Operation Details
export const showMemoryRegionsAtom = atomWithStorage('showMemoryRegions', true); // Used in Buffers and Operation Details
export const renderMemoryLayoutAtom = atomWithStorage('renderMemoryLayout', false); // Used in Buffers and Operation Details
```

The first argument is the storage key — pick something stable; renaming it later orphans existing users' settings.

### Key persisted data by a shared identity helper, not by a display name

Preference flags get a fixed key, but data stored *per domain entity* needs a derived one, and the derivation belongs in a single exported helper next to the equality check it must agree with:

`src/functions/remoteConnection.ts`

```ts
export const isSameConnection = (a?: RemoteConnection | null, b?: RemoteConnection | null): boolean =>
    !!a && !!b && a.name === b.name && a.host === b.host && a.port === b.port;

export const remoteConnectionKey = (connection?: RemoteConnection | null): string =>
    connection ? `${connection.name}|${connection.host}|${connection.port}` : '';
```

**Rationale.** Every consumer that keys data by that entity must use the same helper — storage keys (`savedReportFoldersKey` in `src/hooks/useRemote.tsx`), React list keys, and `find`/`map` lookups alike. Two risks, both silent:

- **Keying on a display name.** Names aren't unique. A name-keyed cache lets two connections share a slot while `isSameConnection` counts them as distinct, so deleting or renaming one discards the other's data — the bug that moved these keys off `connection.name`.
- **A key that disagrees with the equality check.** If the key covers fewer fields than `isSame*` compares (or more), entities that compare equal land in different slots, or vice versa. Deriving both from adjacent helpers over the same fields keeps them honest; if you add a field to the identity, both change together.

**Changing a key's shape is a migration.** The key is a compatibility surface exactly like an `atomWithStorage` key. When the shape changes, existing entries become unreachable *and* orphaned — the delete path only ever targets the new shape, so they're never cleaned up. Add a one-time read fallback that looks up the old shape, re-writes under the new one, and deletes the stale entry, with a test that seeds an old-format key.

---

## Network layer

### Use `axiosInstance` for HTTP requests; never call raw `axios.get/post/put/delete` at a call site

**Rationale.** The shared instance in `src/libs/axiosInstance.ts` carries two interceptors every consumer depends on: a request interceptor that injects `instanceId` into query params, and a response interceptor that auto-retries the operations endpoint when a large payload comes back as a string instead of an array. Bypassing the instance means losing both.

**Scope.** This rule applies to **HTTP request methods** (`.get/.post/.put/.delete/.patch/.head`). Importing types and helpers from the `axios` package — `AxiosError`, `AxiosProgressEvent`, `AxiosRequestConfig`, `HttpStatusCode`, `axios.isAxiosError` — at a call site is fine and idiomatic; you'll see this pattern in `src/functions/getResponseError.ts`, `src/hooks/useRemote.tsx`, `src/hooks/useAPI.tsx`, and elsewhere. The thing to never do is `axios.get(url, ...)` at a call site — that bypasses the interceptors.

`src/libs/axiosInstance.ts`

```ts
const axiosInstance = axios.create({
    maxContentLength: Infinity,
    maxBodyLength: Infinity,
    baseURL,
});
```

`src/libs/axiosInstance.ts`

```ts
axiosInstance.interceptors.request.use(
    (config) => {
        const instanceId = getOrCreateInstanceId();

        if (instanceId) {
            // Add the instanceId to the query params
            config.params = {
                ...config.params,
                instanceId,
            };
        }

        return config;
    },
    …
);
```

### `instanceId` travels as a query parameter, never in the URL path

For HTTP API calls going through `axiosInstance`, the frontend never embeds the instance ID in the URL — it's set once by the request interceptor and read on the backend by `@with_instance` (`backend/ttnn_visualizer/decorators.py`) via `request.args.get("instanceId")`. Endpoints that take an `:id` path parameter mean something else (e.g. `/api/operations/<operation_id>` is an operation ID, not an instance ID).

**Don't.** Building a URL like `${Endpoints.OPERATIONS_LIST}/${instanceId}` collides with the operation-detail route shape and loses session scoping for every other call sharing the axios config.

**Documented exception.** The unload flush in `src/functions/recordEvent.ts` calls `navigator.sendBeacon` rather than `axiosInstance`, because a beacon is the only request the browser guarantees to send while the document is being discarded. It therefore gets neither interceptor, and composes `BASE_PATH` + `Endpoints.EVENT_LOGGING` by hand — deliberately without `instanceId`, since `POST /api/event-log/events` is deployment/session-scoped and takes no `@with_instance`. The body must be a `Blob` typed `application/json`: the route requires that content type so the request stays non-simple and a hostile origin needs a preflight `ALLOWED_ORIGINS` refuses, and a bare-string beacon is sent as `text/plain` and rejected.

**Documented exception.** The Socket.IO connection URL is built at module scope in `src/libs/SocketProvider.tsx` (`io(\`${BASE_PATH}?instanceId=${getOrCreateInstanceId()}\`)`) because `io(...)` doesn't go through axios and there's no interceptor to inject the param. The instance ID still travels as a `?instanceId=...` query string — just one assembled by hand rather than injected.

**Report-bound read errors.** Memory report routes (`/api/operations`, `/api/tensors`, `/api/buffers`, …) open the instance's `profiler_path` via `LocalQueryRunner` (`backend/ttnn_visualizer/queries.py`); performance routes (`/api/performance/...`) open `performance_path` via `backend/ttnn_visualizer/csv_queries.py`. Status codes:

| Condition | HTTP | Body `error` |
|-----------|------|--------------|
| `instanceId` query param absent | **400** | `Missing required query parameter: instanceId` (`@with_instance`) |
| `instanceId` present, instance has no `profiler_path` | **404** | `No memory report loaded for this instance` (`ProfilerReportNotLoadedException`) |
| `instanceId` present, instance has no `performance_path` | **404** | `No performance report loaded for this instance` (`PerformanceReportNotLoadedException`) |
| `profiler_path` set but `db.sqlite` missing on disk | **404** | `Memory report database not found.` (`DatabaseFileNotFoundException`); the path goes to the server log only, as hosted error bodies reach untrusted callers |
| `performance_path` set but its device log or `ops_perf_results` CSV missing on disk | **404** | `Performance report not found.` (`PerformanceReportFilesNotFoundException`); the path goes to the server log only. A hosted upload past its retention is the usual cause ([Hosted uploads are removed](#hosted-uploads-are-removed)) |
| `db.sqlite` can only be read by writing to it first: a `db.sqlite-journal` sits beside it, or it is in WAL mode with no `-wal` or `-shm` in a folder the server cannot write to | **409** | `The memory report's database cannot be read as it is: …` (`ReportDatabaseNeedsRecovery`). Not 422, which the frontend reads from `/api/report-metadata` as a legacy report that still opens. See [A report's database is opened read-only](#a-reports-database-is-opened-read-only) |
| `db.sqlite` holds a view, trigger, virtual table or generated column | **409** | `The memory report's database cannot be read: it holds a view, trigger, virtual table or generated column, …` (`ReportDatabaseRefused`). A hosted upload of one, or of a damaged database, is refused as a 422 and discarded. See [A report's database is read within bounds](#a-reports-database-is-read-within-bounds) |
| One request's reads took SQLite longer than half the worker's timeout, up to `HOSTED_REPORT_QUERY_SECONDS` (30 s), under `SERVER_MODE`, or `REPORT_QUERY_SECONDS` (120 s) elsewhere | **503** | `Reading the memory report's database took longer than a request may, so the read was stopped.` (`ReportQueryDeadlineExceeded`) |

Arbitrary `instanceId` strings are valid tab identifiers — the server creates the row on first request — so `?instanceId=fake-instance-id` without a prior upload/sync gets **404**, not **400**.

Both `…NotLoadedException` classes inherit from `ReportNotLoadedException` and share one 404 handler in `app.py`; the body string lives on each subclass as `DEFAULT_MESSAGE` so call sites raise without a message argument. Helpers raise at the top of every path that touches a missing report path, so routes don't need a parallel `if not instance.<kind>_path` guard **when the helper is the next thing they call**.

Routes that **dereference `instance.<kind>_path` directly** before invoking a helper must keep an explicit `raise <Kind>ReportNotLoadedException()` at the top — otherwise mypy fails (`Path(None)`) and runtime crashes. NPE and MLIR routes do their own filesystem IO and still use per-route `response_not_found()` guards.

The `?name=` performance swap is no longer one of those cases: `views.py::_apply_requested_performance_name` owns the whole block — reading the query param, honouring the `SERVER_MODE` gate, collapsing the value through `sanitise_path_segment`, and raising when no report is loaded. `get_performance_results_report`, `get_performance_data_raw` and `get_performance_device_meta` call it rather than resolving a name themselves; new routes that accept `?name=` should do the same instead of rebuilding `Path(instance.performance_path).parent / name`.

### Cross-cutting retries belong in the interceptor, not in individual hooks

The operations endpoint occasionally returns a string instead of an array under heavy load. The response interceptor handles this with `MAX_RETRIES = 3` and exponential backoff (`src/libs/axiosInstance.ts`). Don't replicate retry logic inside a `queryFn` — extend the interceptor instead so every consumer of the endpoint benefits.

### The `socket` instance is module-scope in `SocketProvider`

**Rationale.** React StrictMode mounts then re-mounts components in development. A `socket = io(...)` call inside the provider's body (or even inside a `useState` initialiser) would re-open the connection on every mount, double the listeners, and surface as duplicate `fileTransferProgress` updates in dev. Module scope guarantees one connection per page load.

`src/libs/SocketProvider.tsx`

```tsx
const { BASE_PATH } = getServerConfig();

const socket = io(`${BASE_PATH}?instanceId=${getOrCreateInstanceId()}`);

const SocketContext = createContext<SocketContextType>(null);
```

Listeners live inside `useEffect`. The convention is to pair every `socket.on(name)` with a matching `socket.off(name)` in the cleanup so the singleton's listener list doesn't leak across mounts:

`src/libs/SocketProvider.tsx`

```tsx
return () => {
    // socket.offAny();
    socket.off('connect');
    socket.off('disconnect');
    socket.off('connect_error');
    socket.off('reconnect');
    socket.off('fileTransferProgress');
};
```

Adding a new event handler? Add the matching `off()` in the same change. Don't introduce a second `io(...)` call elsewhere in the codebase — the connection is shared.

---

## Data fetching (React Query)

### Every hook is typed `useQuery<Data, AxiosError>`

Don't let the error parameter fall back to `unknown`. Call sites depend on `AxiosError` shape — most commonly `error?.status === HttpStatusCode.UnprocessableEntity`.

`src/hooks/useAPI.tsx`

```tsx
return useQuery<Buffer[], AxiosError>({
    queryFn: () => fetchAllBuffersData(bufferType),
    queryKey: ['fetch-all-buffers', bufferType, activeProfilerReport?.path],
    staleTime: Infinity,
```

### Query keys are tuples of `['kebab-string-name', ...reactiveDeps]`

The first element is the human-readable name, then every reactive value the query depends on. Re-used keys (invalidated from another module) are exported as `*_QUERY_KEY` constants.

Report-bound queries must include the active report's identity in the key (typically `activeProfilerReport?.path` or `activePerformanceReport?.path`). Operation ids reset per report, so a key like `['get-operation-detail', operationId]` collides across reports and serves stale payloads when the same id is revisited under a different report. See #1674.

`src/hooks/useAPI.tsx`

```tsx
queryKey: ['get-operation-buffers', operationId, activeProfilerReport?.path],
```

### `staleTime: Infinity` for report-bound queries

If the underlying data only changes when the user loads a different report (i.e. `activeProfilerReportAtom` shifts), use `staleTime: Infinity` — that pins React Query and avoids unnecessary background refetches on focus/network reconnect.

Time-bound or session-bound queries use a finite value:

`src/hooks/useAPI.tsx`

```tsx
queryKey: ['fetch-npe', fileName],
…
staleTime: 30000,
```

### Report-bound caches are dropped by side

Every report-bound key names its report's side by its first element. The names live in `src/definitions/ReportQueryKeys.ts`, each side's under it with the set that declares that side: `MEMORY_REPORT_QUERY_KEYS` or `PERFORMANCE_REPORT_QUERY_KEYS`. The performance key builders in `performanceReportQueryKey.ts` take their names from there. A new report-bound query adds its name to that file and to its side's set; `tests/dropReportCaches.spec.ts` fails for a name in neither.

`dropReportCaches(queryClient, ReportKind.PROFILER | ReportKind.PERFORMANCE)` drops one side's queries and leaves the other alone (#2458). Choosing a memory report keeps the performance report's rows, and the other way round. These rules come with it:

- **Drop before activating.** Dropping after would throw away the reads that activating and `markReportLoadPending` have just started, and ask the server for them twice.
- **Don't drop on a failed upload, unless it went into the active report's folder.** Nothing was activated, so the report on screen is still the active one. Locally an upload lands under its folder name, though, so a failed one into the active local report's folder may have replaced some of its files. No key changes then, so `refreshReportCaches` resets that side in place, which reaches its mounted readers where a drop would not, and `refreshLocalComparisonReport` does the same for a local comparison of that name.
- **Don't drop when the local report chosen is already active.** Re-selecting it would otherwise download the whole report again. A remote pick always drops: a re-sync can change the report under the same path, and so under the same keys.
- **Keep the comparisons on a local list pick.** `{ keepComparisons: true }` keeps them: a pick from the list changes no folder's files, and each comparison's key holds its own folder and filters, so it cannot answer for the new report. Uploads, remote picks and closes drop them with the rest of the side.
- **Drop when a report is closed for good.** Deleting the active folder or removing its connection drops its side too, since nothing will read that data again.

What no drop covers is released by `gcTime`: a comparison removed from the list, a report the range slider unloads after an error, and every filter combination the tab has moved off. Whole-report payloads are released quickly for that reason. The performance report, the comparisons, the operations list, the buffers and the tensors are each a whole report: 12 MB per performance report at 10k rows. `applyReportQueryLifetimes` (`src/functions/reportQueryLifetimes.ts`) gives them a 30-second `gcTime` on the app's client, set in `main.tsx`. That is long enough to survive a route hop and well short of the 5-minute default. It is set with `setQueryDefaults` rather than on each hook, so a test's own client keeps the `gcTime` it chose. A new whole-report key joins `WHOLE_REPORT_QUERY_KEYS`. A whole payload on neither report side, such as an MLIR graph, joins `STANDALONE_PAYLOAD_QUERY_KEYS` in the same file instead: no report switch drops it, so `gcTime` is its only release. `staleTime: Infinity` is unchanged: a cached report never goes stale, it is only released sooner.

### `enabled` to gate dependent queries

When a query depends on another query's result (e.g. only fetch detail when a list returned an ID), set `enabled` rather than throwing in `queryFn`:

```ts
return useQuery({
    queryFn: () => fetchOperationDetails(operationId),
    queryKey: ['get-operation-detail', operationId, activeProfilerReport?.path],
    enabled: operationId !== null,
});
```

### View-filtered and link-pinned performance reports are different queries

There are two hooks for the performance report, and picking the wrong one is a correctness bug rather than a style slip:

- **`usePerformanceReport(name)`** — the report as the performance tab is displaying it, with every view filter applied. For rendering the tab.
- **`useLinkedPerformanceReport()`** — the same report pinned to devices merged, host ops hidden, whole run, default grouping, tracing mode off. For *anything that decides whether two reports describe the same run*: the link badge, the perf-table Op column, L1-pressure columns, tensor-drawer gating, the graph perf overlay, top-N annotations.

Link status is a property of the reports, not of the current view. Resolving it from the filtered query means toggling **Merge devices** flips the badge to "Failed to link" and drops every dependent feature with it — and `usePersistReportLinks` (mounted via `ReportLinkRecorder` in `Layout`) persists that verdict to `localStorage`, so the failure outlives the toggle (#1812).

Build both keys through `src/functions/performanceReportQueryKey.ts` rather than assembling one inline, so the two cannot drift into keying on different filters. **Every** filter is pinned, so `getLinkedPerformanceReportParams()` takes no arguments — a view control that needs threading through it is a sign the call site wants `usePerformanceReport` instead.

`tracingMode` was the last carve-out, and pinning it matters more since tt-perf-report 1.5.0. `tracingMode` suppresses the `HOST START TS` sort in `generate_perf_report`. Up to 1.4.0, `merge_device_rows` ended by re-sorting on `ORIGINAL_ROW`, so on the link query's merged path the row sequence was raw CSV order whatever the toggle said. 1.5.0 keeps the pre-merge order instead: `merge_device_rows` records each row's position as `_REPORT_ORDER`, a merged op takes the earliest of its devices' positions, and `_restore_report_order` sorts on that. The sort now survives the merge, so tracing off gives host-start order and tracing on gives raw CSV order, on a single-device report as on any other. Following the toggle would therefore move the link answer, which is exactly what pinning prevents. `backend/ttnn_visualizer/tests/test_perf_report_merge_order.py` pins this, so a release that changes it fails there rather than leaving this section wrong.

The pinned value is off, so link resolution sees host-start order. The carve-out existed because a trace-captured run's host start times are capture times, and its traced (raw) order was thought to be the one that lines up with the memory report. Under 1.4.0 that worry could not arise; under 1.5.0 it can, and host-start order has not yet been checked against a real trace-captured pair. If such a pair fails to link, this is the first place to look.

Two consequences worth knowing before touching this. Pinning `tracingMode` **adds** Tracing mode to the controls whose toggle forks the link query onto a second `perf-results/report` build for the session, so it makes #1886 more pressing, not less. And `merge_device_rows` pairs per-device queues positionally, so on a multi-device report a changed input order can still change which physical row represents a merged op — pinning makes that deterministic rather than eliminating it.

### Share derived values with `memoiseLatest`, not `useMemo`

`useMemo` caches per hook invocation. A derived value read by several hooks *and* by one component instance per virtualised row is therefore recomputed once per consumer, even though every consumer sees the same query data — an O(rows) match plus a flatMap, per row.

`useMemo` also dies with its component. A whole-report pass behind a single consumer that unmounts often is the other case that pays: the buffer summary renders only its active tab, so the Allocation sizes tab would recount the run on every return. `getRunAllocations` (`src/functions/getRunAllocations.ts`) keeps that count across mounts.

`src/functions/memoiseLatest.ts` is a module-level cache of one, keyed on reference-equal arguments:

`src/hooks/useAPI.tsx`

```ts
const getDeviceOperationListPerf = memoiseLatest(matchDeviceOperationsToPerf);

export const useGetDeviceOperationListPerf = () =>
    getDeviceOperationListPerf(deviceOperations, (data ?? EMPTY_PERF_RETURN).report, devices?.length ?? 0);
```

Three constraints come with it:

- **Every argument must come from a source all consumers share** — a query result, not a per-caller `useMemo`. A cache of one degrades to *no* cache when two live callers pass different arguments, and then hands each a fresh identity, invalidating every downstream `useMemo` keyed on the result. Note the `EMPTY_PERF_RETURN.report` fallback above rather than `data?.report ?? []`: a fresh `[]` per render would miss the cache every time.
- **Results are shared, so treat them as immutable.** Sorting or pushing in place corrupts every other consumer's view. Copy first (`useSortTable` does).
- **The cache outlives the query data.** Drop a report's queries through `dropReportCaches(queryClient, kind)` rather than a bare `removeQueries` or `queryClient.clear()`. It resets these caches with them; without that, the previous report's rows stay reachable from module state for the lifetime of the page. A new cache goes into the matching side's reset there.

A single-consumer cache has no reader to keep its queries alive once its component unmounts, so `gcTime` evicts them after 30 seconds while the cache would still pin their payloads. `getRunAllocations` therefore also resets once the client no longer holds one of its cached arguments, because the query was removed, reset or refetched with new data. Such a cache registers its release in `applyReportQueryLifetimes` (`src/functions/reportQueryLifetimes.ts`), which `main.tsx` applies to the app's client; it returns the unsubscribe. A spec applies it to its own client through `applyTestReportQueryLifetimes` (`tests/helpers/reportQueryLifetimes.ts`), which undoes it when the test finishes, rather than keeping the unsubscribe itself.

---

## Errors and toasts

### Funnel error-string extraction through `getResponseError`

The helper in `src/functions/getResponseError.ts` handles `AxiosError` (looking for `{ error: string }` in `error.response.data`), plain `Error` instances, raw strings, and an optional fallback. Don't reach into `error.response.data.error` inline at the call site.

```ts
import getResponseError from '../functions/getResponseError';

try {
    await mutation();
} catch (err) {
    const message = getResponseError(err, 'Upload failed');
    setStatus(message);
}
```

### Emit toasts via `createToastNotification`

`src/functions/createToastNotification.tsx` is the single entry point, and the only module that calls `react-toastify`'s `toast`. The default export wraps the `ToastFileChange` template the rest of the app uses and delegates to `toast[type](...)`, so the same call site can produce info/success/warning/error toasts.

```ts
import createToastNotification from '../functions/createToastNotification';
import { ToastType } from '../definitions/ToastType';

createToastNotification('MLIR', file.name, ToastType.SUCCESS);
```

Two named exports cover the cases the template doesn't. Reach for them only when you need what they add — a different toast body, per-toast options, or the toast's `Id`:

- **`createToast(content, options?, type?)`** takes arbitrary content and returns the `Id`, for a toast the app has to address later.
- **`dismissToast(toastId?)`** closes one toast, or every open toast when called with no argument.

`useBufferFocus` is the case they exist for: its toast persists until dismissed (`autoClose: false`), and its `Id` goes into `activeToastAtom` so selecting a different buffer can dismiss the previous one.

```tsx
const toastInstance: Id = createToast(<ToastTensorMessage … />, { autoClose: false, onClick: resetBufferFocus });

setActiveToast(toastInstance);
```

Defaults belong on the `<ToastContainer>` in `Layout.tsx`, which is mounted once; `options` is for per-toast departures from them, not a second place to set defaults.

**Don't.** Importing `toast` from `react-toastify` anywhere else creates two parallel toast pipelines and breaks the visual contract, and `no-restricted-imports` fails the build for it — the wrapper module carries the only override. Importing the *types* (`Id`, `ToastOptions`) at a call site is unrestricted; `activeToastAtom` is typed `Id | null`.

### A click on nothing that handles it dismisses a focused buffer

Operation Details and Buffer Summary call **`useBufferFocusDismissal()`** (`src/hooks/useBufferFocusDismissal.ts`). While `isBufferFocusedAtom` holds, a capture-phase listener on `document` clears the focus and its toast when a click was both **pressed and released on nothing that handles it**. A target handles its own click when it sits inside any of these:

- a control: a button, a link with an `href`, a form control or label, an element with an interactive role, or anything tabbable;
- a plot or canvas, where a click picks a buffer;
- the toast, which dismisses itself;
- a portalled Blueprint popup, a slider, or a surface marked **`KEEPS_BUFFER_FOCUS_CLASS`** (`src/definitions/BufferFocus.ts`).

A click that ends a text selection in what it clicked is not a dismissal either. The list lives in `src/functions/bufferFocusDismissal.ts`.

**Rationale.** It replaced a full-page overlay that caught clicks by stacking order rather than by what was clicked. The overlay covered table cells and headings, and swallowed the first click on navigation buttons rendered before it. It also could not cover the rail without disabling the rail's buttons. Judging the press as well as the click keeps a press on a control that slides off from counting, and keeps a release a browser retargets, such as plotly's drag cover, from counting. (#2042)

**When to mark a surface.** A new clickable element on these pages should be a semantic control or carry an interactive role, which `jsx-a11y` already asks for. Mark it with `KEEPS_BUFFER_FOCUS_CLASS` when it is a surface a click shouldn't dismiss from but isn't a control. Today that means:

- the panel describing the focused tensor;
- the topology view that opens over the page;
- the memory legend's rows.

A chart or graph drawn without Plotly, or a popover rendered inline (`usePortal={false}`), needs the marker too, or every click on it dismisses the focus.

```tsx
<aside className={classNames('plot-tensor-details', KEEPS_BUFFER_FOCUS_CLASS)}>
```

**Don't.** Don't stop a click's propagation to keep the focus: the listener judges in the capture phase, before any handler runs. Don't add the focus check to `useBufferFocus` either. Every virtualised Buffer Summary row calls that hook, so each row would add its own document listener.

---

## Event logging (frontend)

`src/functions/recordEvent.ts` buffers events and posts them to `POST /api/event-log/events`. Local installs append to `~/.ttnn-visualizer/usage/events.log`; `SERVER_MODE` appends to `/data/usage/<event-log-id>/events.log`, where the server-derived log partition key lives in the signed Flask session cookie. The backend never forwards raw events. The one export path is the opt-in aggregate projection that the local launcher pushes to the endpoint in `collection.json`, which never runs under `SERVER_MODE`; hosted deployments have no collection beyond this log. The browser-to-backend post is local only on a local installation and crosses the network under `SERVER_MODE`. The invariants below are not visible from either side alone.

### `event_logging.py` owns the vocabulary; the frontend and user reference are copies

**Rationale.** Validation is server-side because a client cannot enforce it — anything `ALLOWED_ORIGINS` permits could post. The failure mode is silent: the route answers **422** for an event it can't parse and the client swallows it by design, so a divergence produces no runtime error anywhere.

`backend/ttnn_visualizer/tests/test_event_logging_frontend_parity.py` pins more than the enums: the detail fields each client event declares, the route path, the `{ events }` envelope key, and that a full batch of the largest event still fits `MAX_EVENT_LOG_REQUEST_BYTES`. `backend/ttnn_visualizer/tests/test_event_logging_docs_parity.py` separately pins the structured event, field and enum reference in `docs/src/event-logging.md`.

The event list exists to answer Q1–Q5 in #1819, not to accumulate counters. Every proposed event must name the decision it informs. **Adding or changing an event, detail field or closed value means updating `event_logging.py`, the client copy where applicable, and the user reference in one commit.** The two parity tests are the review gate: a code-only vocabulary change, or prose that omits part of the bounded schema, must fail CI.

### Hosted identity stays in the path

The event-logging endpoint is the narrow exception to `@local_only`: hosted clients may post the same closed event vocabulary, but they never choose where it lands. `event_logging.py::ensure_event_log_id` mints a 32-character UUID hex log partition key inside Flask's signed session, and path resolution requires that exact form plus containment under `/data/usage`. It is neither Flask's session identifier nor a user identity. Never use the caller-controlled `instanceId`, a query parameter, request JSON, or the raw signed cookie value.

One hosted session gets one directory; the identifier is not copied into logfmt and nothing may export directory names or per-user series, and the hosted app has no collector of its own. Minting it does not make a session permanent, although the existing upload flow can later make the whole cookie permanent for Flask's default 31-day lifetime. `create_app` refuses `SERVER_MODE` unless `SECRET_KEY` is non-default and meets the minimum byte length stated in `docs/src/event-logging.md` (declared as a startup requirement — read [Startup requirements](#startup-requirements) before changing it), which is the canonical copy of that number and the one `test_event_logging_docs_parity.py` reads — a floor against an obviously-short key, not a strength check, and a stopgap pending #2002. The writer caps hosted logs at 1,024, serialises cross-worker reservations under `.quota.lock`, limits new logs to 60 per minute across workers, and limits each worker to 120 batches per log per minute. The 10 MiB per-file cap therefore has a bounded aggregate worst case; deployment retention reclaims slots after collection, while edge controls absorb rates above the worker-aware application limits.

### Three caps, and each pair has to stay consistent

| Constant | Where | What it bounds |
|---|---|---|
| `MAX_BUFFERED_EVENTS` | `src/functions/recordEvent.ts` | Events the client holds, and the size of a batch it builds |
| `MAX_EVENT_LOG_BATCH_EVENTS` | `backend/ttnn_visualizer/event_logging.py` | Lines one `os.write` in `_append_line` must hold — **write atomicity**, not an HTTP body |
| `MAX_EVENT_LOG_REQUEST_BYTES` | `backend/ttnn_visualizer/views.py` | Bytes one page may post per request (`request.max_content_length`) |

The first two **must be equal**, so a batch the client builds can never be refused wholesale; the third must fit a full batch of the largest event. The batch cap lives in `event_logging.py`, beside the atomicity guarantee it bounds — raising it in `views.py` alone would silently relax that guarantee, and `_write_events` enforces it so a second caller can't bypass the route.

### The unload beacon must send a `Blob` typed `application/json`

The route calls `request.get_json(silent=True)` **without** `force=True` on purpose: requiring `application/json` makes the request non-simple, so a hostile origin needs a preflight `ALLOWED_ORIGINS` refuses. A bare-string `sendBeacon` goes as `text/plain` and is rejected.

```ts
navigator.sendBeacon(getEventLogEndpointUrl(), new Blob([body], { type: 'application/json' }));
```

**Don't** pass the JSON string directly — this is the one place a content type is a trust boundary rather than a formality (see [CORS is a trust boundary](#cors-is-a-trust-boundary-not-deployment-plumbing)). The beacon is also a documented exception to the [`axiosInstance` rule](#use-axiosinstance-for-http-requests-never-call-raw-axiosgetpostputdelete-at-a-call-site), composing `BASE_PATH` + `Endpoints.EVENT_LOGGING` by hand the way axios's `combineURLs` does so a non-root `BASE_PATH` still resolves.

### Failures are silent, and batches are never re-buffered

The endpoint answers **204** whether it wrote, whether recording is switched off for the deployment, or whether the batch was dropped — so there is nothing to branch on and the client never backs off. A refused or unreachable endpoint therefore *drops* the batch: re-buffering would grow the buffer without bound for the life of the tab, and a malformed batch would be resubmitted forever. Overflow past `MAX_BUFFERED_EVENTS` is dropped for the same reason.

The only diagnostic is a `console.warn` under `import.meta.env.DEV` carrying **the status only** — never a response body, which would put server text back into a subsystem whose whole point is that it holds none. Warn from the rejection path as well as the success path: axios resolves only on 2xx, so a 422 never reaches `.then`.

### Recording stays off the render path

`recordEvent` costs a predicate and an array push and never flushes inline — these events instrument the NPE timeline and the performance table, where per-frame and per-row work is what the [canvas rules](#canvas-and-rendering-performance) exist to prevent. The scheduled flush bounds the request rate however fast a caller records, and `requestIdleCallback` is armed only *after* the coalescing window elapses: its `timeout` is an upper bound on the delay, not a lower one, so on a quiet tab each event would otherwise get its own request.

### The route's decorator stack is a deliberate exception

```python
@api.route("/event-log/events", methods=["POST"])
def ingest_event_log_events():
```

No `@with_instance`, because event logging is deployment/session-scoped rather than report-scoped — an exception to the rule every report-backed route follows, not an omission to tidy up. No `@timer`, because the endpoint is called often by design. No `@local_only`, because this is the single ingest path intentionally enabled under `SERVER_MODE`. Nothing is authenticated and CORS does not govern non-browser clients, so the handler derives hosted identity from the signed session and validates against a closed schema. Every event is validated before any is written, so a batch carrying one bad event appends nothing.

`initEventLogging()` is called once, from `Layout`, rather than registering listeners at module scope — so importing the module has no side effect. Its teardown **drains** rather than discards, since it has already cancelled the pending flush.

---

## File organization and modules

### `src/definitions/` vs `src/model/`

- **`src/definitions/`** holds *primitives* — enums, route/endpoint maps, plot/colour configs, plain interfaces with no behaviour. Examples: `Endpoints.ts`, `Routes.ts`, `TestIds.ts`, `GraphColors.ts`, `BufferSummary.ts`, `TopNAnnotations.ts` (enums / labels / shared annotation result shapes).
- **`src/model/`** holds *domain types* — API response shapes (often interfaces that mirror a backend model), persisted app-domain records, sometimes classes with methods. Examples: `APIData.ts`, `BufferType.ts`, `MLIRJsonModel.ts`, `NPEModel.ts`, `ClusterModel.ts`, `MemoryConfig.ts`, `L1Pressure.ts`, `ReportLinks.ts` (`ReportLink` / `ReportLinkAccess`), `Signpost.ts`, `CoreCoord.ts`.

Rule of thumb: **if it mirrors a backend response (or a persisted domain record), it's a model.** If it's a constant, mapping, or enum used purely on the frontend, it's a definition.

**Same basename on both sides.** Where a feature owns both configuration and a record, the two halves keep the same filename in their respective directories rather than one file straddling the line — `definitions/PerfTable.ts` (`ColumnKeys`, `Columns`, `BoundType`) beside `model/PerfTable.ts` (`PerfTableRow`, `TypedPerfTableRow`); likewise `RemoteConnection.ts`, `MlirServer.ts`, and `ReportLinks.ts`. `definitions/PlotConfigurations.ts` keeps the layout and colour configs; the plotly types carrying a `Tensor` live in `model/PlotData.ts`.

**Scope.** This split is mandatory everywhere, not just in new code.

### `src/routes/`

Page components and React Router configuration live under **`src/routes/`** (`Home.tsx`, `Operations.tsx`, `routeObjectList.tsx`, …). Absolute path strings stay in **`src/definitions/Routes.ts`** (`ROUTES`); `routeObjectList` maps those paths to page elements, and `RouteRequirements` derives each route's report requirement from `NAVIGATION_ITEMS`. Don't put page modules under `definitions/` or inline router trees in `main.tsx` outside `routeObjectList`.

### Centralize URLs in `Endpoints`

API URLs live in the `Endpoints` enum:

`src/definitions/Endpoints.ts`

```ts
enum Endpoints {
    BUFFER = '/api/buffer',
    BUFFERS_LIST = '/api/buffers',
    BUFFER_PAGES = '/api/buffer-pages',
    // …
}
```

Never inline a string URL in a component or hook. New endpoints get a new enum entry first.

### Centralize routes in `ROUTES`

Frontend route paths live in `src/definitions/Routes.ts` (a `Object.freeze`'d const). Same logic as endpoints — never hardcode `'/operations'` in a `<Link>` or a `useNavigate(...)` call.

### Centralize test IDs in `TEST_IDS`

`src/definitions/TestIds.ts` exports a frozen `TEST_IDS` const. Components reference it from their `data-testid={TEST_IDS.something}` attribute; tests reference it from their `getByTestId(TEST_IDS.something)` calls. No hardcoded test-id strings on either side — that's how test brittleness creeps in.

---

## Routing and page metadata

### Frontend route definitions go through `routeObjectList`

`ROUTES` (`src/definitions/Routes.ts`) holds absolute paths so that `<Link to={ROUTES.OPERATIONS} />` reads naturally. React Router's nested-route children take **relative** paths, so `stripFirstSlash` in `src/routes/routeObjectList.tsx` bridges the two and keeps `ROUTES` as the single source of truth:

```tsx
export const routeObjectList = [
    { index: true, element: <Home /> },
    { path: stripFirstSlash(ROUTES.OPERATIONS), element: <Operations /> },
    { path: stripFirstSlash(`${ROUTES.OPERATIONS}/:operationId`), element: <OperationDetails /> },
    …
];
```

New routes add an entry to `routeObjectList`. `main.tsx` consumes `routeObjectList` and nothing else — don't hardcode routes into `createBrowserRouter` separately.

If the page needs an active report, set the `requirement` on its `NAVIGATION_ITEMS` entry in `src/definitions/NavigationItems.ts`. `RouteRequirements` is derived from those descriptors, so the rail's enabled state and `ProtectedRoute`'s redirect come from one statement and can't drift; never add to it by hand. A report-backed page with no rail item (`/operations/:operationId`), and any URL other than a guarded item's exact path, isn't guarded by `ProtectedRoute` — see the comment at its lookup — so such a page has to handle a missing report itself.

### Page titles via `react-helmet-async`; layout sets the template, routes set the title

`Layout.tsx` declares `titleTemplate='%s | TT-NN Visualizer'` once, and each route file mounts its own `<Helmet title='Operations' />`. `HelmetProvider` is mounted at the top of the tree in `src/main.tsx` — don't add a second provider or override `titleTemplate` at the page level.

---

## Naming

### Function-name prefixes carry meaning

| Prefix | Purpose | Example |
|---|---|---|
| `use*` | React hook (must follow rules of hooks) | `useReportMetadata`, `useNpe` |
| `handle*` | Event handler bound to a UI event | `handleFileChange`, `handleNodeClick` |
| `get*` | Pure accessor or formatter | `getResponseError`, `getNodeRelationToFocused` |
| `is*`, `has*` | Boolean predicate | `isDeviceOperation`, `hasRangeSelected` |
| `fetch*` | Async axios wrapper returning `Promise<T>` | `fetchInstance`, `fetchBufferPages` |
| `with*` | A copy of its input with a field added or replaced; also a wrapper that runs a callback inside some state | `withParsedMemoryConfig`, `withExternalEndpoints`, `withActivatingReport` |

`src/hooks/useAPI.tsx`

```tsx
export const fetchInstance = async (): Promise<Instance | null> => {
    const response = await axiosInstance.get<Instance>(Endpoints.INSTANCE);
    return response?.data ?? null;
};

export const updateInstance = async (payload: Partial<Instance>): Promise<Instance | null> => {
    const response = await axiosInstance.put<Instance>(Endpoints.INSTANCE, payload);
    return response?.data ?? null;
};
```

If you find yourself mixing prefixes (e.g. `getUserData` doing an `await fetch(...)`), the prefix is wrong — rename to `fetchUserData`.

### Prefer named constants over magic strings or numbers

Module-level constants use **`SCREAMING_SNAKE_CASE`** — declared at the outer scope of the file, not inside a function or block. Use `const` (no `export`) for module-private values; export shared constants from a sensible central place like `src/definitions/` (see [File organization](#file-organization-and-modules)) rather than ad-hoc from a leaf component.

Inline literals lose the *why*. `setTimeout(retry, 500)` and `if (status === 'started')` read as folklore. Once a literal has a name, reviewers can see intent without re-reading every call site, and shared values can't drift between reader and writer.

**Apply when the literal carries semantic meaning**, regardless of how many call sites it has:

- User-visible copy repeated in multiple places, or product-specific phrasing (`'Preparing transfer…'`, `'No files found'`).
- Status / mode / kind keys used in equality checks (`status === 'started'` → use the enum or a `STATUS_*` const).
- Thresholds, durations, retry counts, debounce/poll intervals, byte sizes (`MAX_RETRIES`, `ELAPSED_REFRESH_MS`).
- Storage keys, query keys, endpoint suffixes, header names — anything that needs to stay in lockstep across reader/writer (`'fetch-all-buffers'` is already exported as `*_QUERY_KEY`).
- The same literal in test setup and production code (promote, then import on both sides).

**Don't sprawl** to literals that are self-explanatory at the call site:

- Arithmetic plumbing (`arr.length - 1`, `index + 1`, `total > 0`, division by `100`, `Math.floor(x / 60)`).
- Array indices on a tuple whose shape is local (`[head] = pathParts`).
- Constructor arguments that are obvious in context (`new Date(0)`, `JSON.stringify(obj, null, 2)`).
- One-shot regex literals that are clearer inline than as a named const.

**Counter-example (don't):**

```tsx
setInterval(() => setNow(Date.now()), 1000);

if (retries < 3) {
    setTimeout(retry, 500);
}
```

**Good:**

```tsx
const ELAPSED_REFRESH_MS = 1000;
const MAX_RETRIES = 3;
const RETRY_BACKOFF_MS = 500;

setInterval(() => setNow(Date.now()), ELAPSED_REFRESH_MS);

if (retries < MAX_RETRIES) {
    setTimeout(retry, RETRY_BACKOFF_MS);
}
```

When the literal is a user-facing string that already has a canonical home — e.g. the status-keyed map in `src/functions/getFileStatusLabel.ts` — route the new copy through that helper instead of introducing a parallel `*_LABEL` const at the call site. The point is *one* source of truth, not just "anywhere but inline". Colour literals and shared layout values follow the stricter rules under [CSS / SCSS](#css--scss) (CSS custom property / SCSS variable, not a TS const).

### Prefer an enum for a related set of constants

When literals come in a *related set* — status values, mode kinds, validation states, toast types — collect them in an `enum` rather than scattering N independent `SCREAMING_SNAKE_CASE` consts. An enum buys things a bag of consts can't:

- **Exhaustive checks for free.** `Record<MLIRValidationError, { title: string }>` (`src/components/MlirProcessingStatus.tsx`) is a compile error the moment a new enum member is added without a label.
- **One canonical symbol.** Components compare `errorCode === MLIRValidationError.INVALID_JSON` against a single import instead of four sibling consts whose relationship has to be inferred by name.
- **Pairs with the type-side rule.** [Prefer named enums over string-literal unions](#prefer-named-enums-over-string-literal-unions-when-the-union-has-semantic-meaning) covers the *type* side (`'input' | 'output'` → `enum NodeRelation`); this rule covers the *runtime-value* side (`'idle' | 'progress' | 'ok' | 'failed' | 'warning'` literals scattered across modules → `enum ConnectionTestStates`).

**Apply when** the literals belong to one closed semantic set, are referenced from more than one module (equality checks, switches, object keys), or come from a backend response that the frontend wants compile-time confidence about handling exhaustively.

**Don't reach for an enum when** the values are independent constants that share nothing but a `const` keyword (`MAX_RETRIES`, `RETRY_BACKOFF_MS`, `ELAPSED_REFRESH_MS` — individually named, not bolted into a synthetic enum), or when the set is a TypeScript type union used only as a type — the [string-literal-union rule](#prefer-named-enums-over-string-literal-unions-when-the-union-has-semantic-meaning) handles that.

**Numeric vs string-valued.** Default to **string-valued** enums when the value crosses any serialisation boundary (logs, JSON, URL params, storage keys, backend-string comparisons). Numeric enums are reserved for purely internal sets. `ConnectionTestStates` (`src/definitions/ConnectionStatus.ts`) is the canonical numeric exception — `backend/ttnn_visualizer/tests/test_file_uploads.py` deliberately asserts on `ConnectionTestStates.FAILED.value` (i.e. `2`), so reordering members silently breaks the wire contract. New numeric enums need that kind of cross-stack lock-in to justify the choice.

**Good** (string-valued enum, used at every call site):

```ts
// src/definitions/ToastType.ts
export enum ToastType {
    INFO = 'info',
    SUCCESS = 'success',
    WARNING = 'warning',
    ERROR = 'error',
}

createToastNotification('MLIR', file.name, ToastType.SUCCESS);
```

**Don't** — never reintroduce the underlying value at a call site, even when the literal would compile:

```ts
createToastNotification('MLIR', file.name, 'success' as ToastType); // bypasses the enum
```

### Backend module-private helpers prefix with a single underscore

```python
def _file_path_from_stack_source_request(stack_trace: str) -> Path:
    ...
```

The underscore signals "not part of this module's public API" and excludes the function from `from foo import *` semantics.

This covers helpers in **test modules** too — `_documented_boolean_defaults` in `test_settings.py` — where the prefix also reads as "not a test case". Pytest fixtures are the exception: pytest resolves them by name from the test signature, so they stay unprefixed, as do `unittest` lifecycle methods (`setUp`, `tearDownClass`).

---

## Lint discipline

### Pre-existing lints are not yours to fix in unrelated PRs

If you find a long-standing lint warning while touching code nearby, surface it (in PR description or a follow-up issue) — don't sprawl the diff. Reviewers will reject scope creep faster than they'll reject the lint.

### Suppressions require an explanatory comment

```ts
// eslint-disable-next-line @typescript-eslint/no-explicit-any
function processLegacyPayload(payload: any) { … }
```

```python
# type: ignore[attr-defined]  # SQLAlchemy 2.x typing gap, fixed in next major
result = query.first()
```

If you can't articulate why the suppression is correct, you don't yet understand the warning.

### Assess validity before suppressing

ESLint warnings often point at a real latent issue. Example: a `react-hooks/refs-in-render` warning on a `useMemo` that reads `someRef.current` looked spurious — turns out the cleanest fix was promoting the ref to a `useMemo` that holds the value directly, which also removed a `useEffect` and made the intent explicit. The lint was right; the suppression would have hidden it.

### Floating promises require an explicit `void` (or IIFE)

`@typescript-eslint/no-floating-promises` is configured as **error** with `ignoreVoid: true` and `ignoreIIFE: true`:

`eslint.config.cjs`

```js
'@typescript-eslint/no-floating-promises': [
    'error',
    {
        ignoreVoid: true,
        ignoreIIFE: true,
    },
],
```

Practically:

```ts
// ❌ Flagged — silent unhandled-rejection risk
queryClient.invalidateQueries({ queryKey: ['fetch-tensors'] });

// ✅ Acknowledged fire-and-forget
void queryClient.invalidateQueries({ queryKey: ['fetch-tensors'] });
```

The lint exists to surface "did you forget to `await`?" — when the answer is genuinely "no, this is intentionally background", the explicit `void` documents the intent so reviewers don't have to re-derive it.

### Pinned ESLint rules

#### `no-param-reassign` — allow mutating parameter properties

Airbnb-base enables `no-param-reassign` with `props: true` (forbids `fn(arg) { arg.foo = … }`). We override to `props: false` so in-place mutation of object properties on parameters remains allowed — common in axios interceptors, graph builders, and reduce-style accumulators passed by reference.

`eslint.config.cjs`

```js
'no-param-reassign': ['error', { props: false }], // overrides airbnb-base `props: true`
```

Reassigning the parameter binding itself (`arg = …`) is still an error. Only property writes on the parameter object are permitted.

#### `react/display-name` — off

`plugin:react/recommended` would error on anonymous components (e.g. `memo(...)`, Blueprint `ItemRenderer` factories). Full Airbnb (previously pulled in via erb) disabled this rule; we pin it off for the same reason. Named `function`/`const` components are still encouraged; this avoids noise on inline render callbacks that aren't exported.

```js
'react/display-name': 'off',
```

#### `react/no-danger` — warn

Flags `dangerouslySetInnerHTML` (XSS risk). Configured as **warn** so existing, reviewed suppressions stay valid under `--max-warnings 0`. New uses need a justification comment on the `eslint-disable-next-line`:

```tsx
// HTML tags are escaped by hljs
// eslint-disable-next-line react/no-danger
<code dangerouslySetInnerHTML={{ __html: highlighted }} />
```

See `StackTrace.tsx`, `SourceFileOverlay.tsx`, and `DeviceOperationsFullRender.tsx` for the established pattern. Prefer safer alternatives when hljs (or similar trusted escaping) isn't in play.

#### JavaScript config files

`eslint.config.cjs` is linted via a dedicated flat-config block (`files: ['**/*.cjs']`) with CommonJS-appropriate rule relaxations (`@typescript-eslint/no-require-imports` off, etc.). The ESM `stylelint.config.mjs` has its own block. CI includes changed `.cjs` and `.mjs` files in the frontend lint step (`.github/workflows/lint-and-test.yml`).

---

## Testing

### Frontend: Vitest + `@testing-library/react`

Run with `pnpm test`. Tests live in `tests/` at the repo root — see [the dedicated subsection below](#frontend-tests-live-in-tests-at-the-repo-root-not-co-located-with-source) for the layout breakdown.

### Backend: pytest + the shared `client` fixture

The Flask test client (`app.test_client()`) is exposed as the `client` fixture in `backend/ttnn_visualizer/tests/conftest.py`. Routes are mounted under the **`{BASE_PATH}api`** prefix — `backend/ttnn_visualizer/app.py` registers the `api = Blueprint("api", __name__)` blueprint with `url_prefix=f"{app.config['BASE_PATH']}api"`. When `BASE_PATH` is `/` (the default in `conftest.app` and in single-tenant deployments) the effective prefix is `/api`; when `BASE_PATH` is something like `/visualizer/` the prefix becomes `/visualizer/api`. Tests run against `conftest.app` so `/api/...` is the right path in test URLs — just don't hard-code that assumption into production-facing docs or curl examples. Endpoints decorated with `@with_instance` require an `instanceId` query param — the `make_report` fixture returns one. Pass it through `query_string={...}` (see the dedicated subsection below).

Every fixture that builds an app starts from **`base_test_settings`** in `backend/ttnn_visualizer/tests/fixture_settings.py`, not from a hand-rolled dict. Three `conftest.app` defaults bite in particular:

- **`SERVER_MODE=True`** — `@local_only` handlers like `/api/remote/mlir/upload` return `403 Forbidden` until you override it.
- **`LOCAL_DATA_DIRECTORY` is a `str`** but production `settings.py` initialises it as a `Path` and handlers do `data_directory / config["MLIR_DIRECTORY_NAME"]`. Cast it to `Path` in the test so you exercise the same operand types as the deployed app.
- **The settings in `PINNED_ENV_SETTINGS` are pinned away from the environment**, `TT_METAL_HOME` among them. `DefaultConfig` reads them from the environment and `TT_METAL_HOME` is exported on any machine that profiles TT-Metal, so an unpinned fixture serves reports from a TT-Metal tree the test never created. A fixture that genuinely wants one passes it to `base_test_settings` explicitly — see `direct_mode_app` in `views/test_report_deletion.py`. Adding an overridable setting means classifying it: `test_the_test_fixtures_pin_every_env_reachable_setting` fails until you do. See #1869.

**Pinning a setting and unsetting its variable are not the same thing**, and the difference is easy to get backwards. `Config` is a process singleton whose class attributes bind at *import*, and `override_with_env_variables` skips any key whose variable is unset — so `monkeypatch.delenv` cannot un-bind an import-time value, and for anything reaching an app the only lever is `settings_override`, which `create_app` applies last. For a test that constructs a config itself, pick by how the value arrives: `delenv` when it comes through the override loop or a live descriptor, `monkeypatch.setattr(DefaultConfig, ...)` when the class body bound it, and **both** when either alone still reads the operator's value (`DEV_SERVER_HOST` in `test_settings.py`). Beware blanket env scrubbing in an autouse fixture: `test_the_documented_defaults_match_the_code_defaults` reads `os.environ` as *input* to decide what to skip, so deleting a variable turns that test red.

The first two overrides match the canonical pattern at `backend/ttnn_visualizer/tests/test_file_uploads.py`. A runnable example:

```python
def test_local_upload_rejects_invalid_extension(app, client, make_report):
    instance_id = make_report()
    app.config["SERVER_MODE"] = False
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])

    response = client.post(
        "/api/local/upload/npe",
        query_string={"instanceId": instance_id},
        data={"files": (BytesIO(b"hello"), "evil.exe")},
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json()["status"] == ConnectionTestStates.FAILED.value
```

`StatusMessage.status` is a `ConnectionTestStates` enum (`FAILED` serialises as `2`). Use `caplog` for log assertions, `tmp_path` for filesystem-touching tests. Don't construct a raw `werkzeug.test.Client` — go through the Flask wrapper so the app context and request hooks fire correctly.

### Build shared fixture helpers for large test suites

When a suite (characterisation tests, refactor regressions) needs more than a couple of common setups, factor them into a `tests/<feature>Fixtures/` module rather than copy-pasting. Pattern in the repo:

- `tests/mlirFixtures/builders.ts` — primitive builders (nodes, edges, cliques, chains)
- `tests/mlirFixtures/scenarios.ts` — curated graph scenarios stitched together from builders
- `tests/mlirFixtures/invariants.ts` — cross-cutting invariants (e.g. "every edge endpoint resolves to a known node")

Tests then look like `expect(graphInvariantHolds(result, NODE_HAS_UNIQUE_ID)).toBe(true)` instead of repeating the same loop in every spec.

### Frontend tests live in `tests/` at the repo root, not co-located with source

**Rationale.** Vitest picks up both layouts, but the codebase has settled on a single location. Co-located `*.spec.ts` files would mean test scaffolding leaks into the source tree even when `noEmit` keeps it out of the build; centralising in `tests/` keeps the source tree focused on shipping code and makes fixtures shareable.

Layout:

- `tests/<name>.spec.ts(x)` — unit / integration tests, one per source unit.
- `tests/helpers/` — shared providers and harnesses (`TestProviders.tsx`, `atomProvider.tsx`, `queryClientProvider.tsx`, `getButtonWithText.tsx`).
- `tests/data/` — JSON fixtures.
- `tests/<feature>Fixtures/` — large characterisation-suite fixture modules.

Use `.spec.ts` for non-React tests, `.spec.tsx` for tests that render JSX. Don't use `.test.ts(x)` — wrong extension for this repo.

### Backend tests: use `client.get(url, query_string={...})` — don't string-concatenate URLs

`query_string=` is the Flask test-client idiom and survives encoding (commas, spaces, unicode) correctly. Manual concatenation drifts: `?foo=&bar=` produces empty-string params that the backend then has to disambiguate from `None`.

`backend/ttnn_visualizer/tests/views/test_remote_stack_source_routes.py`

```python
def test_stack_source_availability_requires_instance(client):
    response = client.get(
        "/api/remote/stack-trace/test", query_string={"filePath": "/some/path"}
    )
    assert response.status_code == HTTPStatus.NOT_FOUND
```

### When mocking, patch where the symbol is *bound*, not where it's defined

**Rationale.** `views.py` does `from ttnn_visualizer.stack_trace_source import read_stack_source_local` at module load. Patching `ttnn_visualizer.stack_trace_source.read_stack_source_local` after that import has happened replaces the *defining* module's binding — but `views.py` already captured its own reference, so the view code calls the real function. Always patch the consumer's namespace.

`backend/ttnn_visualizer/tests/views/test_remote_stack_source_routes.py`

```python
def test_stack_source_content_local_read_sets_no_store(app, client, make_report):
    instance_id = make_report()
    app.config["SERVER_MODE"] = False
    with patch(
        "ttnn_visualizer.views.read_stack_source_local",
        return_value=("print('hi')\n", "/abs/resolved.py", False),
    ):
        response = client.get(
            "/api/remote/stack-trace/read",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )
    assert response.status_code == HTTPStatus.OK
```

If a patch "isn't taking", the path is almost always pointing at the source module instead of the consumer.

---

## Canvas and rendering performance

Applies on touch, to views that draw data-proportional visuals (NPE chip cluster and
timeline today). The canonical examples are `src/components/npe/ChipCongestionCanvas.tsx`
and `src/components/npe/NPETimelineComponent.tsx`.

### Downsample time series to one column per device pixel

Never emit one rect (or one DOM node) per datum when the data outnumbers the pixels.
Reduce to at most one column per **device** pixel and summarise each column with a
**max**, not a mean or a last-wins write. Sub-pixel rects are not just wasted work —
they blend, so an isolated spike disappears, which for a congestion view is a
correctness bug. Keep the reduction pure and separate from colour mapping
(`src/functions/reduceToColumns.ts`) so a palette change doesn't rescan the series.

### Cap the raster scale

Backing stores scale with `devicePixelRatio × any on-screen scale`, and area grows
with the square. Clamp the linear scale (see `MAX_BACKING_SCALE`) — uncapped, a
multi-chip cluster under a zoom control can ask for hundreds of MB, at which point the
browser silently discards buffers and elements render blank rather than slow.

### High-frequency feedback goes on its own layer, never through state

Hover markers, playheads and similar per-pointer/per-tick visuals get a separate
element and are moved imperatively via a ref, or positioned in CSS. Routing pointer
position or scrub position through React state re-renders the owning view on every
event. Prefer a positioned element over a second canvas when the visual is a single
border or line — a full-size backing store buys nothing.

Cache `getBoundingClientRect()` for pointer hit-testing and invalidate it on
resize/scroll; reading it per `mousemove` forces a synchronous layout flush.

### `memo()` makes prop stability a contract

When a component is wrapped in `memo()`, every prop must be a primitive, a
`useCallback`-stable handler, or a memoized value — and callers must not pass inline
lambdas or fresh literals. Two consequences worth applying deliberately:

- Prefer a shared module-level frozen constant to `?? []` for an absent collection.
  A fresh literal gives every render a new identity and defeats the memo.
- Narrow handler props to the narrowest signature that works (`onEmptyCellClick: () => void`
  rather than a wide selection handler), so the only thing worth passing is already stable.

Derive an ancestor's effective scale by measuring the element rather than threading
the ancestor's zoom down as a prop — one source of truth, and it stays correct if the
ancestor is ever scaled by another mechanism.

---

## Frontend data integrity

### Validate user-uploaded JSON on the client

If the user uploads a file the app parses as JSON, validate it on the frontend before letting the backend round-trip a 5xx. Cheaper, faster, and the error UI can be friendlier. Pair `try { JSON.parse(...) } catch (e) { ... }` with shape-check predicates (`if (!Array.isArray(data.nodes)) ...`) when the data has known structure. Surface a friendly toast or callout rather than a stack trace.

### Convert client-side validation failures into a synthetic `AxiosError` with a real `HttpStatusCode`

Downstream route components key off `error?.status === HttpStatusCode.UnprocessableEntity` to drive validation-error UI. When the failure is a client-side `JSON.parse` of a fetched payload (e.g. the backend streams uploaded bytes without parsing them), throw a synthetic `AxiosError` with the right status so existing call sites still work:

```tsx
throw new AxiosError(
    'MLIR file is not valid JSON',
    AxiosError.ERR_BAD_RESPONSE,
    response.config,
    response.request,
    { ...response, status: HttpStatusCode.UnprocessableEntity },
);
```

Pass the original `response.config` and `response.request` (omitting them breaks callers that assume they exist), spread the response so type guards on the error shape still work (don't pass a fresh object), and use the numeric `HttpStatusCode` constant from `axios` — call sites compare with `===`.

## Agent-facing tools

### Read a canonical projection, not the view's

`src/functions`/route code shapes report data for the screen: the performance route defaults `hide_host_ops` and `merge_devices` to true and can narrow to a signpost range. Those are display choices, and they are the right ones for a table a person is looking at.

A tool called by an agent has no such person. Hand it view-filtered rows and it will reason confidently over a partial set with nothing rendered beside the answer to make the omission visible — the same failure as [#1883](https://github.com/tenstorrent/ttnn-visualizer/issues/1883), where a link status polluted by view filters silently dropped six downstream features.

So `backend/ttnn_visualizer/agent/` calls the query classes with an explicit projection (`CANONICAL_PROJECTION`) rather than inheriting a route's defaults, and every response repeats the projection it used. Two rules follow:

- **Bounded results only.** Aggregates, top-N or capped slices — never the table. A perf report is 10⁴–10⁵ rows × ~35 fields; an agent's context is a tighter budget than the browser heap that already forced server-side windowing on the NPE view.
- **A number that can mislead carries its caveat in the response.** A total over a partitioned run assumes sequential execution, and summed-across-cores cycles are occupancy rather than elapsed time. Both are stated where the number is returned, not only in the docs.

New tools go in that package and follow both. Adding one to a Flask route instead puts an agent back on the view's projection.

### Document a new tool in the same change that registers it

`docs/src/agent-tools.md` is the only description of this surface an agent's reader ever gets. There is no UI beside it, no schema browser, and nothing that lists the tools at a glance — a client picks from that table and reads the prose under it to know how to interpret what comes back.

So registration is half of adding a tool. The other half is the row in that table saying what it answers, and, where the answer needs one to be read correctly, the caveat in the prose. A tool that is registered but undocumented is invisible to the client that would have chosen it; a caveat that reaches only the response is one an agent has already acted without by the time it reads it.

The same split applies before a call. A rule every tool shares — call `load_report` first, which id is which, the units — goes once in `server.INSTRUCTIONS`, which a client puts in the system prompt ahead of any call. A caveat particular to one tool stays in that tool's description, where it is read as the tool is chosen. Restating a shared rule in each description spends every client's context on it, and moving a tool's own caveat into the instructions hides it from a client that does not show them.

Two things make this sharper than ordinary documentation drift. #2035 puts that page inside the application, at which point a missing row is a hole a user sees rather than a stale file in a repository. And the surface has drifted here before: #2034 was a caveat that was *wrong on the page itself* — `agent-tools.md` told an agent that `memory_profile`'s peak answered the out-of-memory question, which it did not, because the table it reads holds neither circular buffers nor tensors allocated and freed inside one operation.

That sets the bar. What is owed is an accurate row and an accurate caveat, not merely a present one — a missing tool is one an agent never calls, while a wrong caveat is one it acts on.

---

### A report is untrusted input to the tools

A report folder can arrive as an archive or a clone, and whatever a tool returns from it goes into an agent's context, which is a trust boundary of its own: the text can leave the machine, and it can try to steer the agent. Three rules follow.

- **A tool opens a report's files only through a handle.** `ReportRegistry.get` checks the folder first (`require_contained`, over `report_files.uncontained_entries`): a link out of the folder or into a folder below it, or anything but a regular file or a folder, is refused before any reader opens it, as is a folder that cannot be listed. A link may stand only for an entry directly in the folder, because SQLite opens side files beside whatever a database link resolves to. A tt-npe trace and its index are checked by name (`require_trace_contained`), where any link that resolves is refused. A linked `profile_log_device.csv` once returned another file's first line, and a FIFO never returned. Do not build a path from `Instance.profiler_path` or `performance_path` in a tool that has not resolved its handle through the registry in the same call.
- **Report text is cut before it is returned, and never interpolated into the server's own sentences unbounded.** `server` passes every answer through `bounds.bounded_answer` and refuses one past `MAX_ANSWER_BYTES`, so a new field is bounded by default; give it a tighter cut where it has a natural one, and name it in `LONG_ANSWER_FIELDS` (or end its name `_note`) only if it holds prose. `caveat`, `note` and `projection` are the fields the server instructions tell an agent to read before acting: a value from the report goes into one only with its count capped and its shape checked, as `tools.named_sub_devices` does for sub-device ids and `bounds.named_numbers` for a report's devices and ranks. A refusal never advises copying what a link points to into the folder, and a library's `ValueError` that leaves a tool is cut as an unexpected error (`server._refusal_text`), since it can quote a cell whole.
- **A report's first line is read by field, not echoed.** `read_capture_metadata` returns only the fields in `CAPTURE_FIELD_VALUES`, each in its own shape. Add a field there when tt-metal starts writing one.

The web routes read the same files without the folder check, on purpose: in local mode the reader is the person who chose the folder, on their own machine, and under `SERVER_MODE` a report arrives only as uploaded bytes the server writes into files of its own, so it cannot carry a link or a special file, and local paths are not accepted at all.

## Trust boundaries

### `@local_only` and `ALLOWED_ORIGINS` are two separate boundaries

Nothing in the app is authenticated, so these two controls are what stand between a caller and the data. They answer different questions, and satisfying one says nothing about the other:

| Boundary | Question it answers | Failure mode if you get it wrong |
|---|---|---|
| `@local_only` (`backend/ttnn_visualizer/decorators.py`) | *Who may call what?* | A local-only flow (uploads, SSH sync, filesystem access) becomes reachable on the hosted, multi-user deployment |
| `ALLOWED_ORIGINS` (`backend/ttnn_visualizer/settings.py`) | *Which pages may call us at all?* | Any page in the user's browser can read SSH hosts, usernames, and local report paths off their local install, or write to it (uploads, deletes, sync) |

CORS, the half of `ALLOWED_ORIGINS` that covers reads, only ever judges a *cross-origin* page. A page made same-origin by DNS rebinding is refused by the `Host` it sends instead ([below](#the-app-answers-only-to-its-own-names)).

A new endpoint needs a conscious decision on both. `@local_only` returns 403 automatically under `SERVER_MODE`, and the frontend must hide the matching UI via `getServerConfig()` — gating one side only leaves a feature that 403s in the UI or an endpoint anyone can reach.

### Local mode listens on loopback only

Both boundaries above assume a local install can only be reached from the machine it runs on. Local mode opens whatever report path a caller gives `PUT /api/instance`, so on a reachable interface the network could read files as the user who started it (ITSEC-595). `DefaultConfig._keep_local_mode_on_loopback` (`backend/ttnn_visualizer/settings.py`) therefore replaces any `HOST` that `is_loopback_host` refuses, and only when `SERVER_MODE` is off, with `localhost`, and logs a warning naming `--server`. That covers the `HOST` env var, `--host`, and the container default of `0.0.0.0`. It runs before `recompute_derived_settings`, so `GUNICORN_BIND` follows it; `gunicorn_bind_address` brackets an IPv6 literal there, because gunicorn splits an unbracketed one at its colons and `0:0::1`, which `is_loopback_host` accepts, would otherwise bind every interface.

**Why rebind rather than refuse or imply server mode.** Refusing to boot is the #2004 restart loop for every container started without `--server`. Implying `SERVER_MODE` would trip its fatal `SECRET_KEY` startup requirement and set Secure session cookies, which a browser never returns over plain HTTP. Rebinding keeps every deployment booting and never exposes local mode.

**Don't** add a path that binds or listens beyond loopback in local mode — a second listener, a `HOST` escape hatch, a CLI flag that skips the clamp. Serving the network is what `SERVER_MODE` is for, with its hosted posture. A container in server mode, whether by `--server` or `SERVER_MODE=true` in its environment, keeps `0.0.0.0`; one in local mode is reached through host networking or an SSH tunnel, as `docs/src/running-the-application.md` describes.

#### The app refuses other machines, whichever server started it

The rebind only reaches the bind `main()` hands gunicorn. A server started any other way — `gunicorn` run directly (which binds `0.0.0.0:$PORT` whenever `PORT` is set), `flask run --host`, any WSGI server — listens wherever it was told, so `create_app` also wraps `app.wsgi_app` in `_refuse_other_machines` (`app.py`) after every other wrapper it installs (#2621). Unless `SERVER_MODE` is on (read on every request), it answers 403 to any request whose connection peer `is_loopback_peer` refuses; the server has already accepted the connection, so only the response is refused. Installed last, it wraps socket.io's middleware, which `before_request` never sees, and `ProxyFix` where that is installed, so it reads the address the WSGI server reports rather than an `X-Forwarded-For` header. Anything a server wraps around the app itself, such as Werkzeug's debugger under `flask run --debug`, runs before the guard and is not covered (#2674).

#### The app answers only to its own names

A loopback peer is not enough. DNS rebinding points a page's own hostname at 127.0.0.1: the browser on this machine then connects from loopback, and the page is *same-origin* with the app, so CORS never applies to anything it reads. That is the page shell (username, report directory), `GET /api/remote/ssh-config-hosts`, and every report read. The one thing such a request cannot disguise is its `Host` header, which the browser writes from the page's own name. So once the peer passes, the same wrapper refuses, with a 403, any request whose `Host` fails `host_names_this_app` (`settings.py`): it must be a host `_names_this_machine` accepts (any IP literal, `localhost`, the address passed to `--host`) or the hostname of an `ALLOWED_ORIGINS` entry. The port is not compared, since the name is what a rebinding page cannot choose. A missing or empty `Host` is served: every browser sends one, so only a non-browser client arrives without it. A `Host` that is not in a form a browser writes (a name or address, or a bracketed IPv6 address, with an optional port) is refused whatever it starts with: `_hostname_of` reads only up to the first colon, so `host_names_this_app` reads the header once, through `_parsed_host`, and compares only the hostname that strict parse returns; without it a relay that joined two `Host` headers into `localhost:8000,attacker.example` would be served.

The `Host` check trusts an `ALLOWED_ORIGINS` entry by name, on any port and scheme, so it is only as good as that name's resolution. `_refuse_cross_site_writes` and `build_socketio_origin_check` still compare the whole origin exactly, case included, so an entry passes all three only when written as the browser sends it; the user docs say so. A name anybody on the network can answer for, an mDNS `.local` name for one, can be rebound like any other; the user docs say to list a name only the machine itself resolves, such as an `/etc/hosts` alias.

Being the outermost wrapper, the check covers every method and every route, the page shell, static assets and socket.io included, and it reads `HTTP_HOST` as the server received it. `X-Forwarded-Host` is never consulted: a same-origin page sets any header it likes on its own `fetch`, so honouring it would hand the check back to the page. Skipped under `SERVER_MODE`, read per request, because a hosted app is reached under a proxy's hostname it cannot know.

**Don't** widen `_names_this_machine` to hostnames, read the host from a forwarded header, or exempt a route. A local install reached under another name (an `/etc/hosts` alias, an mDNS name, a tunnel's public hostname) is a configuration step: its origin goes in `ALLOWED_ORIGINS`, which `OTHER_HOST_REMEDY` says in the refusal. Refusals are logged like the peer's, at a bounded rate, with the `Host` remembered in the peer's place and a limiter of their own, so the bounds [below](#refusals-log-at-a-bounded-rate) hold per check and neither check's refusals use up the other's warnings. Tests: `tests/test_local_mode_hosts.py`.

#### Where the guard reads the peer

Keep this the only list of each server's peer source; `_connection_peer` points here. The guard asks the connection's socket wherever gunicorn hands one over, because `--proxy-protocol` replaces `REMOTE_ADDR` with whatever client a PROXY line names, and with `--proxy-allow-from '*'` any client may send that line, so a remote one could name `127.0.0.1`. A server configured to rewrite `REMOTE_ADDR` from a header is trusted as configured.

| Server | Peer the guard reads |
|---|---|
| gunicorn's `sync`, `gthread`, `gevent` and `eventlet` workers, which parse HTTP with gunicorn's own parser | The peer of the socket in `gunicorn.socket`, never `REMOTE_ADDR`, which these workers set from a PROXY line under `--proxy-protocol`. A socket whose peer can't be read, or a unix socket, counts as another machine |
| gunicorn's `gevent_pywsgi` and `tornado` workers | `REMOTE_ADDR`, the connection's peer: neither applies `--proxy-protocol`, and `gevent_pywsgi` stores its socket as `gunicorn.sock`, which the guard doesn't read |
| Werkzeug (`flask run`) | `REMOTE_ADDR`, the connection's peer |
| uvicorn | `REMOTE_ADDR`, which `X-Forwarded-For` sets on connections from `FORWARDED_ALLOW_IPS` (`--forwarded-allow-ips`, `127.0.0.1` by default), so `FORWARDED_ALLOW_IPS='*'` lets any client name `127.0.0.1` (#2685) |
| hypercorn | `REMOTE_ADDR`, rewritten only when the app is wrapped in hypercorn's `ProxyFixMiddleware` |

#### A relay on this machine is the last hop

Unless the server rewrites `REMOTE_ADDR` from a header, as uvicorn does by default for a proxy on `127.0.0.1`, the peer is the last hop: a request relayed by a tunnel or proxy on this machine arrives from loopback and is served, whatever client its PROXY line or `X-Forwarded-For` names, and a unix-socket bind reports no IP address and is refused (#2678). The guard can't tell an SSH tunnel from a relay on this machine that accepts other machines' connections, so it serves those too: a service-mesh sidecar such as Istio's Envoy (which delivers from `127.0.0.6`), `kubectl port-forward --address 0.0.0.0`, a tunnel such as ngrok or cloudflared, or a VS Code port forwarded with public visibility. A deployment behind one must run with `--server`. The `Host` check above refuses those of them that deliver under a name of their own, unless `ALLOWED_ORIGINS` lists it; one that keeps `localhost` or an address as the `Host` is still served.

#### Refusals log at a bounded rate

The guard logs a peer's first refusal as a warning and later ones at debug level (and likewise a refused `Host`'s, through a second limiter whose notices say `Host headers` where the peer's say `peers`), remembering the last `REFUSED_PEERS_REMEMBERED` peers per worker, so a scan can't flood the log. It knows each by its first `REFUSED_PEER_KEY_CHARS` characters, so a peer a server took from a header can't grow that memory past a bound. A sender that varies its address, as any IPv6 /64 can, makes every refusal a first, so each worker also warns of at most `REFUSAL_WARNINGS_PER_WINDOW` first refusals per `REFUSAL_WARNING_WINDOW_SECONDS`; past that, one warning (`REFUSAL_CAP_NOTICE`) says further refusals log at debug level until the window ends, and the first new peer refused after it ends warns how many were held back and how long ago that window ended (`REFUSALS_HELD_BACK_NOTICE`).

### A request the SPA makes from its own URL is same-origin

`ALLOWED_ORIGINS` stops another page from *calling* the API, but not from *navigating* the reader to the app. Anything the app does on load from its URL parameters is a same-origin request the allowlist never sees, so any page or link can trigger it. `openReportFromLink` is one: a link's `profiler_path` / `performance_path` make the local app open those directories (#2047). An endpoint reached that way gets the decision a cross-origin one would: `POST /api/instance/local-paths` is `@local_only`, resolves the paths, and opens only a directory holding the files a report needs. That narrows what a crafted link can open; it does not make what it opens trustworthy. A page that can plant a `db.sqlite` somewhere the reader can reach, say through a download to `~/Downloads`, can then link the app to a database it wrote, and that database drives local features such as stack-trace source viewing. The app refuses to be framed ([below](#nothing-may-frame-the-app)), so a page cannot trigger this unseen in a hidden frame; it takes a link the reader follows, and reading anything back still needs another channel. No confirmation step stands in the way today, by choice: a link is opened as soon as it is followed.

A link's path is also refused, on its text and before anything resolves it, when it names a share by host (`\\host\share`, `//host/share`): looking at one makes Windows sign in to that host with the reader's credentials (`_is_network_share_path`, `views.py`). A share mounted at a drive letter or a directory is an ordinary path and still opens.

### Nothing may frame the app

Clicks in a framed local app are the app's own same-origin requests, so `_refuse_cross_site_writes` passes them, and a page that frames the app out of sight can steer the reader's clicks onto its controls, deleting a report among them (#2120). `_refuse_framing` (`app.py`) therefore sends `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY` on every response the Flask app serves, local and hosted. It is an app-wide `after_request` rather than part of `catch_all`, because Flask's static view serves `index.html` too. The refusal is unconditional: the CSP goes out as a policy of its own beside any a route sets, and browsers enforce every policy a response carries, so a route's own `frame-ancestors` cannot widen it, and `X-Frame-Options` is `DENY` whatever the route set. The Vite dev server sends the same two headers on the pages it serves in development (`server.headers` in `vite.config.ts`). Two kinds of response don't carry them: Socket.IO's polling transport answers before Flask's hooks run, and in local debug mode an unhandled error's page is written outside Flask, as is the console of Werkzeug's debugger, which wraps the app. `openReportFromLink` still opens nothing by path inside a frame, as a second layer. Don't add a setting that lets a page frame the app.

### No response may be sniffed, and an API answer is not stored

A report is somebody else's bytes, and its names and cells come back in API responses. `_harden_responses` (`app.py`) is an app-wide `after_request` beside `_refuse_framing`, for the same reason: a new route is covered without opting in, error responses included.

- **`X-Content-Type-Options: nosniff` on every response.** Without it a browser may read a JSON or text response as HTML when it is opened directly, and a crafted report then scripts the app's origin.
- **`Cache-Control: no-store` on an `api` blueprint response that set no policy of its own.** The URL names the instance but the session cookie decides whose it is, so a cache keyed on the URL would hand one session's answer to the next caller. A route that chooses a policy keeps it: the performance report is `private, no-cache` and revalidated by ETag (`perf_report_response.py`), a download keeps what `send_file` sets, and static assets are not the blueprint's.

A fuller `Content-Security-Policy` is not sent: Plotly and Blueprint write inline styles, and the page shell carries an inline config script, so one needs a nonce and a `style-src` decision before it can ship without breaking the SPA.

### A hosted socket joins only its own session's instance

A Socket.IO room is named by `instanceId`, and an instance ID travels in every query string, so holding one must not be enough to listen to its room. Under `SERVER_MODE` the `connect` handler (`sockets.py`) asks `session_owns_hosted_instance` (`decorators.py`), which is the decision `@with_instance` makes for a request. It never mints an owner token: a handshake cannot set a cookie, so a token made there would leave the instance with an owner no request can match. A session without one is refused; the page shell mints it before the socket connects. Locally there is one user and every instance is theirs. This is on top of scoping emits to a room, not instead of it.

### CORS is a trust boundary, not deployment plumbing

**Rationale.** `@local_only` endpoints are the *most* sensitive ones on a local install, not the least: they hand out `~/.ssh/config` host aliases, usernames, and local filesystem paths. Since there's no authentication, the only thing stopping a page served from another localhost port from reading that is the origin allowlist. It stops only that kind of page: CORS judges cross-origin requests, so a page made same-origin by DNS rebinding is outside it, and the `Host` check is what refuses that one. `_build_allowed_origins` therefore defaults to the narrowest set that still works — `http://localhost:<PORT>`, plus the Vite dev server outside production — rather than to `*`. Note that this default names localhost regardless of what the app is bound to: a non-localhost binding works through the same-origin exemption below, not by appearing in the list, so a proxied hostname is a configuration step.

**The socket handshake needs the same allowlist, expressed as a callable.** Socket events carry the same instance-scoped report and file-transfer data as the HTTP API, so `socketio.init_app` is passed `build_socketio_origin_check(...)`. Pass a **callable**, never the bare list: engine.io treats `cors_allowed_origins == []` as *skip the origin check entirely*, so configuring `ALLOWED_ORIGINS=""` to trust nothing would widen the socket to every origin instead of narrowing it. A callable is always consulted.

**Self-derivation stops at hosts that can only mean this machine.** The app still has to talk to itself where the default allowlist can't name the origin in advance, so `_request_own_origins` derives one from the request's `Host`/`X-Forwarded-Host` — but only when `_names_this_machine` accepts it: any IP literal, `localhost`, or the address passed to `--host`. The distinction is what a same-origin claim can be forged from, since self-derivation only ever matches same-origin: DNS rebinding forges one for a *hostname* (a page on `attacker.example` points the name at 127.0.0.1, so its origin and its `Host` agree), but not for an address, because none is resolved. The socket handshake and, on a local install, every HTTP write refuse an unlisted origin outright. `flask_cors` merely withholds headers on reads, and withholds nothing from a rebound page, which is same-origin; on a local install its reads are refused by the `Host` it sends ([above](#the-app-answers-only-to-its-own-names)). Reaching the app under any other hostname, a proxy's included, is a configuration step (`ALLOWED_ORIGINS`); widening `_names_this_machine` to hostnames instead reopens the rebinding path.

**Writes are refused on the request, not just unreadable in the response.** `flask_cors` withholds headers; it does not stop a cross-site page *sending* a "simple" request, and a multipart POST needs no preflight. So on a local install `_refuse_cross_site_writes` (`app.py`) refuses any POST, PUT, PATCH or DELETE whose `Origin` — or `Referer`, when a browser omits `Origin` — fails the same check the socket handshake uses (ITSEC-595). A request carrying neither passes, because browsers always send one cross-site and the CLI, the MCP server and the test client send none. It is app-wide so a new route is covered without opting in, and it is skipped under `SERVER_MODE`, where the app is reached under a proxy hostname that self-derivation deliberately does not trust.

**What the allowlist still does not cover.** It governs which **other** origins may talk to us, not what any given socket event may reveal. Scope emits to the owning instance's room (`emit_file_status`) rather than broadcasting, and treat an upstream that forwards client-supplied `X-Forwarded-*` headers as a separate concern from the origin check.

**Testing.** The origin check is a pure function and should be unit-tested as one (`backend/ttnn_visualizer/tests/test_settings.py`), but also assert the **wiring**: `socketio.test_client` never reaches engine.io's origin gate, so a regression to `"*"` passes a suite that only tests the builder. Check `socketio.server.eio.cors_allowed_origins` is the callable and that it rejects a foreign origin — engine.io owns the gate, so `socketio.Server` has no such attribute of its own. Cover the HTTP half too: `flask_cors` withholds the header rather than refusing the request, so assert an unlisted `Origin` gets no `Access-Control-Allow-Origin` back and a listed one does. Writes go through the request (`tests/test_cross_site_writes.py`): pin the refused side as well as the allowed one — another port on `localhost`, `127.0.0.1` and `[::1]`, and an address `Origin` that differs from `Host` — since a check that ignored the port or trusted any address would still let the app's own requests through.

### A stack-trace source path comes from the caller

`GET /api/remote/stack-trace/read` and `/test` take `?filePath=`. Past the report's own bundled copies, the path is looked up on this machine's tt-metal checkouts or, for an instance with a remote connection, over SSH, where the read is `cat` on any absolute path as the user who owns the keys. The app only ever asks for the file of a frame in a stack trace, so `_may_look_up_stack_source` (`views.py`) allows a lookup only for a path the loaded report itself names: a stored `source_files.path`, or a frame's file in one of its traces, read as the frontend reads frames (`report_references_source_path`, `frame_files`; `tests/operationSummariesParity.spec.ts` holds the app's `parseStackTraceFrames` to the golden `test_operation_summaries_parity.py` writes from `frame_files`). The caller's path is validated first, so one with a `..` component or a control character is refused even where the report names it, and a path the report holds is matched as validation would leave it, trimmed. Any other path gets a 403 on the read and `available: false` on the probe, without touching the filesystem or opening a connection, so the probe is no oracle for which files exist. This narrows a caller to what the report names; it does not vouch for the report, which can name any path that passes validation (`test_a_report_can_name_any_safe_path_for_lookup` records that). Don't add a route that reads a caller's path on the remote host without the same check.

### A remote host's file names are untrusted

A remote sync lists the folder with `find` and fetches each file it names. Those names belong to whoever can write to that folder, on a shared lab machine as much as on a hostile host, and they reach two places on this machine: the local filesystem and an sftp batch script. `sync_files_and_directories` (`sftp_operations.py`) passes every listed file and directory through `_local_destination` before either, and skips one it refuses with a warning, so the rest of the folder still syncs. If every listed file is refused the sync fails with a 422 instead: a backslash in the folder the user chose refuses everything under it, and finishing would stamp an empty folder as synced.

**The local path is checked after it is resolved.** `PurePosixPath.relative_to` is lexical: `/base/../../x` counts as under `/base`. `_local_destination` refuses a `..` segment, then requires the resolved local path to sit inside the resolved destination, which also covers a symlink already in the destination.

**An sftp batch is not a shell script, so `remote_arg` is not enough for it.** `sftp_get_batch` (`remote_command.py`) writes the only batch this app sends and refuses what `shlex.quote` cannot make safe for sftp's own parser:

| What sftp does | What a name could do with it | Rule |
|---|---|---|
| Reads the batch a line at a time, and runs a line starting `!` in a local shell | A newline in a name starts a new command | No control characters |
| Reads `\'` as an escaped quote even inside single quotes | The argument ends somewhere else and the rest parses as more arguments | No backslash before a quote, and none at the end |
| Globs the remote path of `get`, with backslash as its escape | Fetches a different file under this name | No backslash in the remote path |
| Reads a line through a 2048-byte buffer and runs the remainder as a new command | A long path, or one that quoting makes long (each `'` becomes five bytes), is cut mid-argument | The whole line is at most `SFTP_BATCH_LINE_MAX_BYTES` |
| Parses bytes, where these rules check characters | In Shift-JIS, Big5 or GBK one character can end in the byte for a backslash, so a batch written in the locale's encoding carries a `\'` no rule saw | The listing is read and the batch sent as UTF-8 (`SFTP_BATCH_ENCODING`), never the locale's encoding; a name that is not UTF-8 is refused |

Don't build a batch line at a call site, and don't route a new sftp command around the helper. `sftp user@host:path local` is not an argv alternative: sftp builds the same command string from it internally. The scp fallback passes the local path as argv and quotes the remote half for the remote shell, which is what `remote_arg` is for.

**A remote command's output is bounded.** The host also decides how much a command writes, and `subprocess.run(capture_output=True)` holds all of it until the timeout. `SSHClient.execute_command` reads through `run_bounded` (`bounded_subprocess.py`), which kills the command past the limit on either stream and raises `OutputLimitExceeded`; `execute_command` passes `MAX_REMOTE_COMMAND_OUTPUT_BYTES` and turns that into an `SSHException`. `run_bounded` reads both pipes from the calling thread as they become readable, with no reader threads: something the command started (a `ProxyCommand` helper, a connection master) can hold a pipe open past the command, and a thread parked on it would keep the pipe and its capture for as long, or block the close that follows a timeout. Its output is decoded as UTF-8 with undecodable bytes replaced, so a capture cut mid-character is still a timeout. The listing and `cat` calls in `sftp_operations.py`, the `scp` call in `ssh_client.py` and `ssh-keyscan` in `known_hosts.py` still capture whole output under their timeouts, and a sync's download size is not capped, since real reports run to gigabytes; a new call that reads a remote's output goes through `run_bounded`.

**The host field is held to a host's shape.** `sanitise_remote_host_segment` (`models.py`) accepts a hostname, an `~/.ssh/config` alias or an IP literal: letters, digits, `.`, `-`, `_`, and `:` and `%` for IPv6. The value reaches `ssh` and `ssh-keyscan` argv and names a `known_hosts` entry and a local folder; whitespace and commas separate names in such an entry and a newline starts another.

**Testing.** `test_sftp_itself_fetches_exactly_the_file_an_accepted_name_names` (`tests/test_remote_command.py`) runs the real `sftp` against a local `sftp-server` over a pipe, because the rules are only as good as their reading of sftp's parser. It fails rather than skips under `CI`, and the backend job installs the server for it.

---

## Upload security

### Apply `Path(filename).name` at the boundary

`werkzeug.FileStorage.filename` is client-controlled and can contain `../`, absolute paths, backslashes, or platform-specific separators. **Treat it as untrusted input.**

```python
from pathlib import Path

prefixed_filename = f"{prefix}{Path(file.filename).name}"
dest_path = Path(target_directory) / prefixed_filename
```

`Path(...).name` on POSIX (our Linux/macOS deployments) collapses `/`-separated traversal: `'../../etc/passwd'` → `'passwd'`, `'/absolute/path'` → `'path'`.

**Caveat.** `\` isn't a path separator under `PurePosixPath`, so backslash-separated paths and Windows drive-letter prefixes (`'..\\..\\etc\\passwd'`, `'C:\\evil\\file'`) survive `.name` unchanged — they become literal filename characters inside the target directory, so containment holds, but the helper isn't a full cross-platform sanitiser. If a deployment needs to handle Windows-style filenames, layer on `werkzeug.utils.secure_filename` or an equivalent normalisation step.

Add a regression test that submits a crafted traversal filename and asserts the file lands inside the intended directory.

### Guard `file.filename` is non-empty before validating extension

```python
for file in files:
    if not file.filename or not file.filename.endswith(".json"):
        return StatusMessage(
            status=ConnectionTestStates.FAILED,
            message="Upload requires a valid .json file",
        ).model_dump()
```

`file.filename` is typed `str | None`. Calling `.endswith()` on `None` raises `AttributeError` and surfaces as a 500.

### Guard against empty `files` list

```python
files = request.files.getlist("files")
if not files:
    return response_bad_request("No files provided")
```

Without the guard, downstream `files[0]` indexing or empty-collection iteration falls over silently or with an opaque error.

> **Note:** the rules above cover **single-file** uploads (NPE, MLIR, future single-blob endpoints). **Folder-upload** branches (profiler/performance report trees) deliberately preserve subpath structure and use a different fix shape — a resolved-path containment check inside `construct_dest_path` that rejects any candidate whose resolved path lands outside the per-report folder (raising `DataFormatError`, which the view handlers map to 422). Don't extend the `.name` collapse pattern into the folder branch; rely on the containment check.
>
> The per-report folder is itself client-controlled (the `folderName` form field, or the leading segment of the first filename), so containment within it proves nothing on its own. `validate_files` refuses any folder name that is not a single plain segment, and `construct_dest_path` also requires the resolved report folder to sit directly under the server-chosen upload directory. Before both checks existed, `folderName=../..` let an unauthenticated upload overwrite the app database (ITSEC-561). A new folder-upload handler must go through `validate_files` and `construct_dest_path`, not compose its own path from the folder name.

**The hosted session cookie holds upload names, never server paths:** it is signed but not encrypted, so any visitor can read it. Record an upload with `_record_hosted_upload`, never by adding `str(path)` to a session list (#2623).

### A report's database is opened read-only

A memory report's `db.sqlite` is untrusted input however it arrived: an upload, a synced folder, or a local folder a colleague sent. Open one only with `read_only_connection` (`backend/ttnn_visualizer/read_only_sqlite.py`), never `sqlite3.connect(path)`.

Opened read-write, SQLite finds a `db.sqlite-journal` beside the database, rolls it back on the first read, and then deletes the file the journal names as its super-journal. An unauthenticated upload of a crafted journal therefore deleted any file the server could, the app database included. `mode=ro` refuses the rollback; the read fails instead, and `LocalQueryRunner` raises `ReportDatabaseNeedsRecovery`, a 409 whose message tells the user to copy the report again once its run has finished. A report copied while TTNN was still writing it reaches the same state honestly, which is why the answer is a message and not a bare 500.

The two read-write opens left are of files the app wrote itself: its own instance database during a data-directory migration (`utils.py`) and the NPE index it builds in a temporary file (`npe_index.py`).

**Uploads refuse a `*-journal` part and leave out a `*-shm`**, case-insensitively because a case-insensitive filesystem finds `db.sqlite-JOURNAL` too. This is the second layer, not the fix.

- A `-journal` refuses the whole upload (`_refuse_a_sqlite_side_file`, called from `construct_dest_path`, so every upload route gets it) with `UploadHoldsUnfinishedWrite`. Its message is fixed text that says what to do, so the routes return it (`_refused_upload_response`); every other refusal quotes a client-chosen file name and keeps the generic 422 body.
- A `-shm` is dropped by `save_uploaded_files` and the rest of the report kept. The browser sends every file in the folder, a folder copied mid-run in WAL mode has one, and nothing needs the uploader's: SQLite builds its own index over a `-wal` when there is none.
- A `-wal` is let through deliberately: a report copied while its run was writing in WAL mode has rows there and nowhere else, and a `-wal` only supplies rows, which whoever uploads the report chooses anyway.

**A newer copy of a database replaces the earlier copy's side files** (`remove_stale_side_files`, called for each file a sync downloads and each part an upload saves). A sync or re-upload overwrites the files it carries and leaves the rest, and a read-only open never clears a `-journal` or `-wal` as a read-write one did. Left there, a `-wal` from the first copy is read over the new database, which then shows the old rows, and a `-journal` from it answers 409 for good. A side file that arrived with the new copy is kept.

**No message the app returns carries the command that clears a journal.** Copying a report again copies a journal its interrupted run left, and the open that rolls it back is the read-write one a crafted journal waits for. The app cannot tell where a folder came from, so `ReportDatabaseNeedsRecovery` and `UploadHoldsUnfinishedWrite` say to re-run the report and point at the documentation. The command lives in [`docs/src/troubleshooting.md`](./docs/src/troubleshooting.md), under a warning that it is only for a report from the reader's own run on the machine that ran it. `test_the_documented_step_makes_an_interrupted_report_readable` runs it as written.

Read-only is about the database file, not its folder. SQLite still creates `-wal` and `-shm` beside a WAL-mode database and may remove a `-wal` it finds beside an empty one; nothing outside the report's folder is touched. A read-only connection cannot checkpoint, so a report with a large `-wal` pays for its recovery on each request.

`ReportDatabaseNeedsRecovery` comes from `LocalQueryRunner` only for a database the runner opened itself. The MCP tools hand it their own read-only connection and keep SQLite's own error.

`test_reports_are_opened_only_through_the_read_only_helper` (`tests/test_report_database_is_read_only.py`) counts the `sqlite3.connect` calls in each backend file, under any import alias, and fails when one is added anywhere.

### A report's database is read within bounds

`read_only_connection` also bounds what a crafted database can make the app's own reads cost. By default the hosted app is one gevent worker and SQLite does not yield while it runs, so a read that does not end holds every user until the worker's timeout (`GUNICORN_TIMEOUT`, 60 s by default) kills it. These live in the connection it returns, so the routes, the upload check and the MCP tools get them from the one place:

- **A schema holds tables and indexes only, and no generated column.** A view answers to a table's name, so a 4 KB upload whose `operations` was a view over an endless recursive query ran inside `fetchall()`. A generated column runs its expression inside the reads that name it, and one instruction of it (`hex(zeroblob(...))`) can take a second. Before a connection's first statement its `sqlite_master` and every table's `table_xinfo` are read once, and a view, trigger, virtual table or generated column raises `ReportDatabaseRefused`, wherever it is and whatever it is named: TT-NN writes none, and a list of the names the app reads would miss the next one added. Both `type` and the SQL are checked, as text, since both are the uploader's to write and SQLite builds from the SQL. Don't check per query; `_check_table_exists` asks whether a table is *there*, not whether a report may be read.
- **`PRAGMA trusted_schema = OFF`**, so what a schema may still hold (expression indexes, `CHECK`s) cannot call a function with side effects.
- **A deadline on SQLite's time over the connection's life**, raising `ReportQueryDeadlineExceeded`: half the timeout gunicorn runs the worker with, read from its command line and `GUNICORN_CMD_ARGS` (`_hosted_query_seconds`), up to `HOSTED_REPORT_QUERY_SECONDS` (30 s), under `SERVER_MODE`, `REPORT_QUERY_SECONDS` (120 s) elsewhere, so a local install's large report keeps the reads it had. With views gone a read ends, but tables can still be crafted to make the app's joins slow. Routes open a connection per request, so it bounds a request. Only time inside SQLite counts (`execute`, the fetches and each row of an iteration are timed), so a reader that takes long over each row, as the L1 replay does parsing a graph, is not stopped. The constants' comments have the measurements behind the figures; `test_the_hosted_deadline_is_half_the_timeout_the_worker_runs_with` pins the hosted one, gunicorn's own 30 s default included: `GUNICORN_TIMEOUT` reaches only a worker the `ttnn-visualizer` command starts. Every test in `test_report_database_is_bounded.py` ends the run with its stack if it runs past 120 s (`_a_hang_fails`), as a bound that breaks hangs rather than fails. `deadline=False` is only for a database the app wrote itself, the NPE index (`_open_index`), whose reads no upload shapes.
- **Two clocks end it.** A progress handler is asked every `_PROGRESS_CHECK_INSTRUCTIONS` instructions, but SQLite asks it only between instructions, and one instruction can be most of a read: `COUNT(*)` is one. So a watchdog thread (`_watch`) also calls `interrupt()` on a connection past its deadline. It is the operating system's thread, started through gevent's originals: a greenlet would wait for the very read it is there to stop.
- **A hosted upload's pages are checked once, whole** (`refuse_a_damaged_database`, `PRAGMA quick_check`). Pages SQLite never writes can point at a shared child, so a 28 KB file counts as trillions of rows, or at themselves, so a 12 KB file returns a 900 MB value and the worker runs out of memory well inside the deadline. `quick_check` follows each page once, about 7 s a GB, so it runs only on the upload, which every hosted report arrives as. It shares the measure's connection and deadline, and runs on gevent's thread pool (`off_the_hub`), so the worker serves other requests meanwhile; that connection is opened with `check_same_thread=False`. A damaged upload is refused as a 422 and discarded. Local reports are their user's own and are not checked.

Statements run through the connection itself are bounded too: since Python 3.11 `Connection.execute` makes its cursor without asking `cursor()`, so the connection writes out `execute`, `executemany` and `executescript`, and its `cursor()` refuses any other factory. The new tests run each case both ways; run them on 3.11 or later after changing the connection.

Both errors are `sqlite3.Error`s, so a caller that treats an unreadable database as absent (`_read_profiler_db`, the report fingerprint) treats these the same, and the MCP tools report them as they report any database error. The routes answer from two handlers on the `api` blueprint (`views.py`): 409 and 503.

The deadline frees the worker with an answer; it does not make a slow read cheap. A legacy report past roughly 400 MB loses its slowest read on the hosted app (every chunk aggregated from `buffer_pages`, 22 s at 301 MB), and the budget is per connection, so a caller repeating a request that reaches it holds the one worker for 30 s each time. Nothing short of moving reads off the event loop, or throttling a report after a 503, changes that.

### Descriptors are parsed without aliases

A report's `cluster_descriptor*.yaml` and `physical_chip_mesh_coordinate_mapping*.yaml` arrive with it and are as untrusted as its database. Parse one only with `load_descriptor` or `load_descriptor_documents` (`backend/ttnn_visualizer/descriptor_yaml.py`), never `yaml.safe_load`.

`safe_load` is safe against code execution, not against cost. Its loader (`_DescriptorLoader`) refuses, as a `yaml.YAMLError` the routes answer with a 400, in every mode:

- **Any alias.** Seven lines of nested aliases (340 bytes) parse in a millisecond into an object that is 39 MB as JSON, and each further line multiplies that by nine. Neither tt-umd nor TT-NN writes one.
- **A number written in more than 64 characters.** PyYAML reads `1:1:1:…` as one base-60 integer in time that grows with the square of its length: 17 s at 512 KiB. A chip's 64-bit id takes 20.
- **What JSON cannot hold** (`!!binary`, `!!set`), and **what fails other than as YAML**: nesting past the interpreter's depth (`RecursionError`), bytes that are not UTF-8, a float too large. These are raised as `yaml.YAMLError` without their cause, as a recursion's traceback is a thousand frames a request.

A size cap cannot stop the first two, so the cap is separate and hosted-only, as the NPE manifest's is: past `MAX_HOSTED_DESCRIPTOR_BYTES` (256 KiB, ten times the largest seen) the file is refused unparsed with a 413 (`DescriptorTooLarge`), because the parser manages 0.15 to 0.4 MB a second inside the request. Both caps read through `read_capped` (`capped_read.py`), which refuses a file that grew past its cap since it was measured.

### Hosted uploads reserve room as their body arrives

Under `SERVER_MODE` an upload can only take space on one volume, the one it is saved to. `HostedUploadRequest` spools every file part there, however small, in `<LOCAL_DATA_DIRECTORY>/.upload-spool`, and a malware scanner's copy waits beside it, named after its worker. All of a request's parts go to one unnamed file, each after the last, so an upload holds one open file however many parts it has. Nothing goes to the worker's memory or the system's temporary directory. A text field is held to `HOSTED_MAX_FORM_MEMORY_SIZE`, 128 KiB, or to `MAX_FORM_MEMORY_SIZE` when that is lower. Werkzeug holds its buffer plus each 64 KiB read to the same limit, so the constant stays well above one read. A `MAX_FORM_MEMORY_SIZE` not well above 64 KiB can refuse large files too, since the buffer may still hold part of a boundary or a part's headers. The parts are held to `MAX_FORM_PARTS` or `HOSTED_MAX_FORM_PARTS`, and the new folders to `MAX_HOSTED_UPLOAD_FOLDERS`.

`@hosted_upload_space_required` checks before anything reads `request.files`, and the upload's reservation then grows as its body arrives:
- **Only multipart.** A body that isn't `multipart/form-data` is refused with a 400 before anything reads it or opens a spool file for it: Werkzeug reads any other form body into memory whole, and none of it is spooled or reserved for.
- **Before reading**, an upload is refused unless it could fit alone at its full size. That is twice the declared `Content-Length`, since the spooled parts and the saved copy both exist until the request ends, plus a block and an inode for every file and folder it may make: one per part, one for the spool file they share, and `MAX_HOSTED_UPLOAD_FOLDERS`, 1,129 inodes at the default 1,000 parts. A body that declares no size counts as the request cap, or `UNBOUNDED_UPLOAD_RESERVATION_BYTES` without one, and is cut off there. A scanner's copy becomes the saved copy by rename, so it adds none.
- **As it arrives**, it holds up to twice the sum of what it has received and one `UPLOAD_RESERVATION_STEP_BYTES`, 2 × (received + 4 MiB), and inodes for up to one `UPLOAD_RESERVATION_STEP_PARTS` more parts than have arrived. It grows only once what it has received passes what it covers, half the bytes it holds, and never past its full size. So a request that stalls holds little more than it has written. A step that would cross the floor ends the upload with the same refusal.
- **The refusal** is a 507 `upload_storage_full`, given when what is free, less every reservation, would fall below the floor, or when the worker's spool files are at their budget (below). The floor is `MIN_HOSTED_FREE_BYTES`; unset, it is a tenth of the volume and at least 5 GiB, and a twentieth of the volume's inodes stay free too. What an upload in flight has already written counts twice, once in the volume's free space and once in its reservation, so uploads are refused up to that much early. When `APP_DATA_DIRECTORY` is on the same volume, set the floor above what its caches may hold, `NPE_INDEX_CACHE_MAX_BYTES` plus `PERFORMANCE_REPORT_CACHE_MAX_BYTES`, 5 GiB by default. The default floor is above that only on a volume over 50 GiB, so a smaller shared volume needs `MIN_HOSTED_FREE_BYTES` set.
- **At the floor.** Nothing removes saved uploads to make room. Once they bring the volume to its floor, every upload gets the 507 until some pass their retention and are removed ([Hosted uploads are removed](#hosted-uploads-are-removed)), or an operator frees space or lowers the floor.
- **Open files.** An upload opens its spool file when it is admitted, before its body is read and before anything is reserved, and holds it until its request ends, beside its connection and a database connection: `DESCRIPTORS_PER_UPLOAD`, three, plus one more for a moment while a part is saved. A worker's uploads may hold `UPLOADS_SHARE_OF_OPEN_FILES`, three quarters, of its soft `RLIMIT_NOFILE` while their bodies arrive, so it holds at most a quarter of the limit in spool files and leaves the rest for everything else; an upload past that budget gets the same refusal. Nothing yet bounds how long a body takes to arrive (#2727), so until something does, whatever fronts the hosted app should time out a request body that stops arriving and cap each client's connections: an upload in flight holds its slot and its reservation until its request ends.
- **It fails closed.** When the room can't be checked, the upload is refused rather than let through: the volume can't be measured, the spool or its file can't be made, a part can't be written to it or read back, the reservations' lock can't be opened or held within `MAX_RESERVATIONS_WAIT_SECONDS`, or their file can't be read (an empty one aside; see Sharing). Keep it that way rather than letting one of these become a 500 or an unchecked write.
- **Sharing.** Reservations live in one file every worker shares, replaced whole (`file_locks.replace_file`) under a separate lock file's polled `flock` (`file_locks.take_flock`, which `perf_report_cache` and the usage-collection locks use too). A worker's requests take turns at the lock file, so only one at a time holds a descriptor on it while the rest wait. A worker killed mid-write leaves the last full one. The file is never synced, which would stall every worker waiting on the lock, so a host crash may leave it empty: that reads as no reservations, since every worker it named went with the host, and a warning names the file. A file that isn't empty but won't parse, such as one a crash left full of NULs, still fails closed until it is removed. All workers must share one pid namespace as well as `APP_DATA_DIRECTORY`: liveness is checked by pid, so a worker in another container or on another machine would take this one's pid as gone and drop its reservations.
- **Release.** `release_upload_reservation` gives a reservation back in `teardown_request`, whatever ends the request. However long a request runs, its reservation counts until then. Only one whose worker has gone, or one of a worker's own whose request has ended, stops counting before it is given back. A scanner copy is swept only once its worker has gone.

So:
- A new hosted upload route takes the decorator, after `@hosted_instance_owner_required`. Without it, a hosted file part raises rather than spool unreserved, so the request gets a 500, and a test walks `app.url_map` to hold every route that reads `request.files`, `form` or `values` to it, `@local_only` ones aside.
- Hosted code that writes derived bytes for an upload, such as an index or a sidecar, reserves them through `hosted_uploads.reserve` before writing and gives them back through `hosted_uploads.release` once they are written: bytes already written show up in what the volume reports free, and bytes about to be written don't. No code does yet; the rule is for the first that does. SQLite's own side files are the one accepted exception: a read-only open of a WAL-mode upload creates a `-shm` beside it after the upload's reservation is released, which is small and bounded by the upload.

`tests/test_hosted_upload_space.py` pins each part.

### Hosted uploads are removed

The floor above stops the volume filling; on its own it also means that once anonymous uploads reach it, every later upload is refused until someone clears the volume by hand. So under `SERVER_MODE` a saved upload is deleted in two ways (`hosted_retention.py`), and local installs in neither:

- **When its session's list drops it.** `SESSION_MAX_UPLOADED_REPORTS` keeps a session's newest uploads of each kind; one that falls off (`_record_hosted_upload`, `_trim_session_report_lists`) is deleted at once by `_remove_unreachable_hosted_uploads`, unless an instance still has it open (`any_instance_reads`), which leaves it to the sweep. No other session ever held its name, so the list and the session's instances were the only ways to it. Entries the event log's cookie trim drops are left to the sweep.
- **When its retention ends.** `_sweep_aged_hosted_uploads` runs before every hosted API request and deletes each upload saved more than `HOSTED_UPLOAD_RETENTION_HOURS` ago (a week by default, never under an hour nor over a million hours), whoever uploaded it and whether or not a tab has it open. It runs at most once per `SWEEP_INTERVAL_SECONDS`, in a worker and across them: the time the next interval counts from is kept in `<APP_DATA_DIRECTORY>/upload-retention.lock`, which a sweep holds by `flock` while it runs, so a second worker stands aside and looks again `SWEEP_RETRY_SECONDS` later. Uploads saved before v0.115.0 are named `<seconds>_<name>`, which can't be told from an operator's folder, so neither a sweep nor a trim removes them: an operator removes them by hand once. An NPE trace's index files carry its name, so they age with it; one left behind goes as an index's removal takes it, leaving a lock a reader holds to that reader. Running before the request means an upload is admitted against the room the sweep just gave back.
- **A sweep is bounded.** It runs inside a request, and its file work holds a gevent worker's whole loop, which gunicorn kills after `GUNICORN_TIMEOUT` of silence. So it removes the oldest it has found first, sleeps 1 ms between uploads so the worker's other requests run (`sleep(0)` under gevent lets none in), and starts no removal after `SWEEP_BUDGET_SECONDS` (2); what is left, the backlog on a first deploy above all, is taken up `SWEEP_RETRY_SECONDS` (30) later instead of a whole interval. Listing may take half the budget, yields every 500 names, and stops once it holds `SWEEP_BATCH` (1000) aged uploads, so a backlog of any size costs a sweep bounded time and memory. Each worker keeps its open listing from one sweep to its next, so every sweep goes on past what the last one listed instead of listing the same names again; it starts a new round once the last one is listed and tried. What could never be removed (a demo report, a link, the wrong kind of entry) is left out as it is listed, and an upload whose removal fails is not tried again that round, so neither holds up the uploads behind it. A folder that can't be listed, or that resolves outside the local data directory, is logged and the others still swept.

**Age is the second in the upload's name**, which `_upload_prefix` wrote and `hosted_upload_time` reads back. Not the folder's times on disk: anything written in a folder moves them, and a visitor who could move them could keep an upload for good. Reading a report therefore never extends its life, by design: sessions cost nothing to make, so an upload that activity kept alive could hold the volume at its floor indefinitely.

**What may be deleted** is decided in one place, `removable_upload`, and everything else stays:
- the name reads as a hosted upload (`<10-digit seconds>_<8 hex>_<name>`) and is not a demo report's; demo reports, the spool and anything an operator put beside them have other names;
- its upload folder resolves to inside `LOCAL_DATA_DIRECTORY`, and is not that directory itself;
- it is a real folder (a report) or a real file (an NPE trace, or the index beside one) directly in that folder, never a link. `shutil.rmtree` removes a link inside a report without following it.

**Deleting goes through `report_removal.py`**, which the local delete routes use too, so a performance report's cached reports and trace indexes, and the index beside an uploaded trace, go with it, and go first: once the folder has gone nothing leads back to them, so a removal cut short between the two would leave them for good. Don't add another `rmtree` of a report. A removal never raises into the request it ran in: one that fails, or meets another worker's, is left for the next sweep.

**An instance may point at an upload that is gone**, since rows outlive uploads. The read answers 404 from the handlers that already cover an unloaded report: `DatabaseFileNotFoundException` for a memory report, `PerformanceReportFilesNotFoundException` for a performance report, and the NPE routes' own `FileNotFoundError` handling. A request already reading the upload when it goes keeps the files it has open. One that has found a performance report's file but not yet opened it, or reopens the device log for another pass, gets the same 404: every such step in `csv_queries.py` runs inside `_reading_performance_file`, which turns a `FileNotFoundError` into `PerformanceReportFilesNotFoundException`; wrap a new one in it too. `test_a_tab_left_open_on_a_swept_upload_is_never_answered_with_a_500` walks every GET route that takes only an instance; a new route that opens a report's files by another path needs the same answer.

There is no per-session byte quota: a session is a cookie anyone can discard, so a quota on one bounds nothing, and the cap on its list already bounds what one session keeps. Limiting how fast one client can upload belongs to the reverse proxy.

`tests/test_hosted_retention.py` pins each part.

---

## Toolchain and package management

### pnpm is the only supported frontend package manager

`engines.pnpm` is set to `">=11"` in `package.json`. Don't use `npm install` or `yarn add` — the lockfile is pnpm-format and will diverge.

### Node version is pinned via `.nvmrc`

Use `nvm use` from the repo root. On Node 16+, `corepack` handles pnpm shimming automatically; if `pnpm` isn't available after a fresh `nvm install`, run `corepack prepare pnpm@<version> --activate`.

### Python: managed via uv at the repo root

The Python version is pinned in [`.python-version`](.python-version). Run `uv python install` (or let `uv sync` install it automatically), then `uv sync` to create `.venv` and install dev dependencies. Use `uv run` (or `pnpm run flask:*`) for backend tooling (`black`, `isort`, `mypy`, `pytest`, `alembic`). Don't install globally.

### Husky runs the pre-commit hook

[`.husky/pre-commit`](.husky/pre-commit) runs lint-staged, then [`scripts/cycode-precommit.sh`](scripts/cycode-precommit.sh), which launches Tenstorrent IT's Cycode scan of the staged changes.

- **The scan is opt-in.** This repo is public, so the launcher does nothing unless you have set it up: `CYCODE_PRECOMMIT_URL` is set (in your shell or the git-ignored `.env`), a verified wrapper is already cached, or `CYCODE_USE_DOCKER=1`. Having the `cycode` CLI on PATH is not an opt-in, because people install it for other repos. Changes to the launcher must keep commits working for someone with none of these.
- **The repository URL stays out of the repo.** The wrapper lives on an internal host. Staff take the URL from IT's guide (linked in the script header) and run `pnpm cycode:auth`; don't commit it, including in `.env.sample`, tests or docs.
- **The wrapper and Docker image are pinned by hash.** The launcher refuses a download that doesn't match `SHA256`. To upgrade, bump `VERSION` and `SHA256` together after reading the new script.
- **Only a private cache is used.** The launcher reads and writes `~/.cache/tt-cycode-precommit` (or the one under `$XDG_CACHE_HOME`) only if no other user can write to it or to a folder above it, sticky folders such as `/tmp` aside, and a wrapper in any other cache isn't an opt-in. It saves the wrapper under a new random name and renames that into place, so it never writes through a name that already exists.
- **Don't call `pnpm exec` from the hook.** pnpm checks dependencies before running a command, so a stale `node_modules` would make every commit run `pnpm install`. Husky already puts `node_modules/.bin` on PATH, so the hook calls `lint-staged` directly.
- **Don't point `core.hooksPath` elsewhere.** IT's standalone setup does this, and it silently disables Husky and lint-staged.

The script header covers `--full`, Docker mode, the `CYCODE_SKIP_PRECOMMIT=1` bypass and how to stop the scan again.

---

## Database schema changes

### New columns go through Alembic migrations

Migrations live in `backend/ttnn_visualizer/alembic/versions/`. The app declares `alembic~=1.18.0` in `pyproject.toml` and runs migrations on startup (`run_alembic_migrations` in `app.py`).

Don't add ad-hoc `ALTER TABLE` statements anywhere in app code. Don't add columns that exist only as SQLAlchemy `Column(...)` declarations without a matching migration — existing databases won't have the column and queries will blow up.

### New columns must be nullable or have a default

```python
class Instance(db.Model):
    mlir_path = Column(String, nullable=True)  # ✅ existing DBs survive until migration runs
```

```python
class Instance(db.Model):
    mlir_path = Column(String, nullable=False)  # ❌ existing DBs break before migration applies
```

---

## Backend conventions

### One module-scope `api = Blueprint("api", __name__)`

`backend/ttnn_visualizer/views.py` declares the single blueprint:

`backend/ttnn_visualizer/views.py`

```python
api = Blueprint("api", __name__)
```

Every route in the file decorates with `@api.route("/path", methods=[...])` and is registered onto `api` at module load. `app.py` mounts the blueprint at `url_prefix=f"{app.config['BASE_PATH']}api"` — `/api` when `BASE_PATH=/` (single-tenant deployments, including tests), `/<prefix>/api` under a prefixed mount. Either way, route definitions in `views.py` use bare paths like `/operations`, not `/api/operations`.

**Don't.** Create a second blueprint for a new endpoint group unless you genuinely need a separate `url_prefix` and lifecycle (e.g. an unauthenticated `/health` namespace). Two blueprints with the same prefix create silent registration-order bugs.

Module-private helpers inside `views.py` (cross-route utilities like rank-parameter parsing) carry a leading underscore — covered under [Naming](#naming). Examples currently in `views.py`: `_file_path_from_stack_source_request`, `_rank_query_param`, `_reject_nonzero_rank_on_legacy_db`, `_stack_source_availability_response`. New cross-endpoint helpers go in the same file with the same prefix; only reach for a separate module if the helper is needed outside `views.py`.

### Prefer `Response(orjson.dumps(payload), mimetype="application/json")` for read-mostly endpoints

**Rationale.** `orjson` is typically **much faster** than the standard-library `json` that `jsonify` uses for encoding, handles `bytes`/`datetime`/`enum.Enum` out of the box, and — critically — supports `orjson.Fragment(...)` for splicing already-serialised JSON blobs into the response without re-parsing. The serializers in `backend/ttnn_visualizer/serializers.py` rely on `orjson.Fragment` to stream `captured_graph` strings straight from the report DB into the response, avoiding a parse/re-dump round trip.

Standard pattern:

`backend/ttnn_visualizer/views.py`

```python
return Response(
    orjson.dumps(serialized_operations),
    mimetype="application/json",
)
```

`jsonify` is still fine for tiny payloads where the performance delta doesn't matter and Flask's request-context coercion adds value — e.g. health checks. **Don't** mix the two patterns inside one endpoint, and don't reach for `orjson.dumps` if the response is `[]` and you'd be returning a `jsonify([])` one line later (`views.py`).

### Module-level logger at the top of every backend module

```python
import logging

logger = logging.getLogger(__name__)
```

Use `logger.info / warning / error / exception` — never `print`. `logger.exception(...)` automatically captures the stack trace in the `except` branch and should be preferred over `logger.error(str(e))`.

### View decorator stack order

Most read endpoints use the two-decorator stack `@api.route → @with_instance → @timer` (e.g. `views.py` for the NPE GET endpoint). Endpoints that must refuse `SERVER_MODE` insert `@local_only` between `@with_instance` and the function:

`backend/ttnn_visualizer/views.py`

```python
@api.route("/profiler/<profiler_name>", methods=["DELETE"])
@with_instance
@local_only
def delete_profiler_report(profiler_name, instance: Instance):
```

- `@api.route` outermost (Flask registers the URL).
- `@with_instance` (from `decorators.py`) resolves the `instanceId` query param into an `instance` kwarg and updates the session's report list. Always present on `/api/*` endpoints.
- `@local_only` (from `decorators.py`), when needed, aborts with 403 in `SERVER_MODE`. Sits **below** `@with_instance` so the 403 fires after instance resolution. It also marks the view (`is_local_only(view)`), and `functools.wraps` carries the marker up the stack, so the gated set can be read from `app.url_map` and `app.view_functions`. The route audit in `test_decorators.py` checks every marked route answers the `@local_only` refusal, and compares the marked set with `GATED_ROUTES`, so gating or un-gating a route means adding or removing its `(rule, method)` there. That one-line edit is deliberate: it puts every change to the `SERVER_MODE` boundary in front of review, and it fails the suite when a route loses `@local_only`, or loses the marker under a decorator that skips `functools.wraps`. It cannot decide which routes *should* be gated, nor see one that checks `SERVER_MODE` inline; that stays a review question.
- `@timer` innermost — wraps just the view body for timing. Used selectively on hot-path read endpoints; not present on every route.

### Error responses go through helpers, not hand-rolled `jsonify`

`backend/ttnn_visualizer/exceptions.py` exposes:

```python
def response_bad_request(message: Optional[str] = None, detail: Optional[str] = None): …
def response_not_found(message: Optional[str] = None, detail: Optional[str] = None): …
def response_forbidden(message: Optional[str] = None, detail: Optional[str] = None, reason: Optional[str] = None): …
def response_not_acceptable(message: Optional[str] = None, detail: Optional[str] = None): …
def response_unprocessable_entity(message: Optional[str] = None, detail: Optional[str] = None): …
def response_insufficient_storage(message: Optional[str] = None, detail: Optional[str] = None, reason: Optional[str] = None): …
def response_internal_server_error(message: Optional[str] = None, detail: Optional[str] = None): …
```

All seven funnel through `error_response(...)` which produces a consistent `{"error": "...", "detail": "..."}` shape and the matching HTTP status code. Don't hand-roll `return jsonify({"error": "..."}), 400` — the frontend's `getResponseError` happens to recognise that minimal shape, but going through the helper buys you (a) the right `HTTPStatus.*` constant so the status code matches the semantic, (b) the optional `detail` field for additional context that the bare `jsonify` form drops, and (c) a single place to evolve the response shape if it ever needs to change. Duplicating the response-building inline diverges over time.

Code with no app context, such as WSGI middleware, can't call `jsonify` and so can't use these helpers. It builds the body with `error_payload(status, message, detail)`, the dict `error_response` sends, and serialises that itself, as `_refuse_other_machines` (`app.py`) does, rather than hand-rolling the dict.

### `StatusMessage` for operational responses

Upload, sync, and connection-test endpoints return a Pydantic `StatusMessage` that carries a `ConnectionTestStates` status alongside the message. The frontend reads `response.data.status` to drive UI state machines (`PROGRESS` → `OK`/`FAILED`/`WARNING`). Use it whenever the response is consumed by a `ConnectionTestStates`-aware UI; use `response_*` helpers for everything else.

### Env-var booleans go through `_parse_env_bool` / `str_to_bool`

```python
SERVER_MODE = _parse_env_bool("SERVER_MODE", False)
```

`bool(os.getenv("SERVER_MODE", "false"))` is **truthy** for the string `"false"` — a common foot-gun.

**Two parse paths, and they must agree.** Every setting is parsed twice: once in the class body at import, and once in `override_with_env_variables` — which runs after `create_app` calls `load_dotenv`, so a `.env` can introduce a spelling the class body never vetted. That is why every rule below is registered **per setting** in a keyed registry (`_ENV_PARSERS`, `_STRICT_BOOLEANS`, `_ENV_ALIASES`, `_ENV_OVERRIDE_SKIP`) rather than passed at a call site: a rule only one path honoured would leave the other accepting what it refuses. The sub-sections that follow are applications of this one premise.

#### `parse_bool` owns the vocabulary; never re-declare the tokens

`parse_bool` (`utils.py`) is the only place the accepted spellings are written down. It returns `True`, `False`, or `None` for a value it doesn't recognise, and `str_to_bool` is a thin wrapper over it (`parse_bool(value) is True`) for query params and other callers where "unrecognised" and "false" are the same answer.

A second copy of the token list drifts, and **both drift directions fail silently**: add a spelling to one and the other rejects a value the rest of the app honours; remove one and it starts meaning `False`. If a caller needs to know that a value was a typo, take `None` from `parse_bool` — don't re-implement the membership test.

This holds outside `settings.py` too: `_is_dev_debug_requested()` in `app.py` (the one read of bare `DEBUG`, behind both the root log level and gunicorn `--reload`) and `devtools/npe_render_probe.py`'s `SERVER_MODE` refusal all call `str_to_bool`. A dev tool that refuses on a *wider* set than the app looks harmless and isn't — it means the two disagree about what the deployment is.

#### The vocabulary is deliberately narrow, and matched across three consumers

Only `true` / `1` / `false` / `0`, case-insensitive and whitespace-trimmed. That is what `.env.sample` documents, what the SPA's `isFlagEnabled` (`src/functions/getServerConfig.ts`) accepts — the predicate behind both `isServerModeEnabled` and `USAGE_RECORDING_ACTIVE`, and — because `str_to_bool` backs them — what the `print_signposts` / `hide_host_ops` / `merge_devices` / `tracing_mode` query params on `GET /api/performance/perf-results/report` accept. So `SERVER_MODE` and `VITE_SERVER_MODE` can't select opposite postures from the same spelling. **Widening one side means widening the others in the same change.**

The query params are the easiest consumer to forget and the least noisy when broken: a spelling that stops being recognised doesn't error, it silently means `False`, so `?hide_host_ops=t` returns a different report rather than a 4xx. The SPA sends real axios booleans, so only scripted callers notice. `backend/ttnn_visualizer/tests/test_perf_report_params.py` pins the contract.

#### Config reports a typo rather than obeying it, and `_STRICT_BOOLEANS` refuses to start

`str_to_bool` maps anything unrecognised to `False`, which for `SERVER_MODE` is the *local* posture — the one whose endpoints publish SSH host, username, and path metadata. So `settings.py` reads booleans through `_parse_env_bool`, which logs the value and keeps the coded default instead.

**`USAGE_RECORDING_DISABLED` is the one exception, because it is an opt-out.** Unset, `false` and `0` keep recording on; `true` and `1` switch it off. `_is_recording_disabled_by_environment` (`event_logging.py`) also switches recording off for an unrecognised value, so `USAGE_RECORDING_DISABLED=yes` cannot accidentally be read as consent to record. `_record_launch` prints the unrecognised value beside the resulting disabled status, keeping the warning and its consequence together instead of emitting a logger warning from every predicate call. The cost of obeying a typo is one missing data point; the cost of ignoring a misspelled opt-out is recording against the operator's apparent intent. The vocabulary itself is unchanged — it still comes from `parse_bool`, and only the treatment of `None` differs. Don't generalise this to other settings, and don't "fix" it back to `str_to_bool`: `test_an_unrecognised_disable_value_switches_recording_off` pins it.

A setting listed in **`_STRICT_BOOLEANS`** raises instead of warning. `SERVER_MODE` is the only member: it is the one boolean whose fallback is itself a security posture, so a value we can't read has to stop the app rather than quietly pick the permissive answer — and the warning that would otherwise cover it is emitted at import, before `create_app` configures logging, so it lands on `stderr` and not in the deployment's logs. Everything else is a feature flag and doesn't warrant refusing to boot.

Strictness is registered per setting for the reason above: a flag only the class body honoured would leave `.env`-introduced typos selecting the local posture.

`MAX_CONTENT_LENGTH` is the second setting that can abort startup, for the same reason by a different route: its class-body call to `_parse_max_content_length` is unguarded, and the value it would fall back to is *no limit at all*, so an unreadable upload cap stops the app rather than silently removing it. Both refusals name the variable and the accepted values, because they are what an operator sees instead of a traceback. Local installs remain unlimited unless an operator configures it. Hosted `SERVER_MODE` gets a 1 GiB default only when nothing configures the setting — neither the environment nor `settings_override` — so `get_effective_max_content_length` takes that presence as an argument rather than inferring it from a `None` that also means "no limit". A positive byte count overrides the default, and an explicitly empty value (or `None` in `settings_override`) remains the no-limit opt-out.

The strict path is import-time, so nothing in-process can exercise it — pytest has already imported the module. `test_importing_settings_refuses_an_unreadable_server_mode` re-imports `settings` in a subprocess; without it, deleting `SERVER_MODE` from `_STRICT_BOOLEANS` leaves the whole suite green.

Because a narrow vocabulary makes previously-accepted spellings fatal, **treat widening or narrowing it as a deployment-affecting change**: a hosted install running `SERVER_MODE=yes` now fails to start rather than silently serving in local posture, which is the intended outcome but still an outage if nobody was told.

#### The hosted posture wins over debug mode

`SERVER_MODE` and a truthy `DEBUG` are mutually exclusive, and `override_with_env_variables` forces `DEBUG` off when both are set. `Flask.debug` is not merely verbosity: it suppresses the catch-all error handler, so an unhandled exception answers an untrusted caller with a traceback, and with `USE_WEBSOCKETS=false` it mounts Werkzeug's interactive console (`DebuggedApplication(evalex=True)`), which evaluates arbitrary Python for whoever reaches it. `middleware()` gates that console on the posture as well, since `settings_override` reaches it without passing through the config layer.

#### `override_with_env_variables` coerces rather than assigns

`_coerce_env_value` parses each environment string back to the declared attribute's type, so setting a variable explicitly no longer undoes the class body's parse. It **declines** what it can't represent — an uncoercible `int`, an unrecognised boolean, and any declared type it has no rule for (the `Path` directories, the engine-options dict) — logging and keeping the declared value rather than handing the app a raw string.

Settings that parse more richly than their type register a named parser in `_ENV_PARSERS`: `SSH_DEFAULT_PORT` (range check) and `MAX_CONTENT_LENGTH` (empty means no limit) would both be broken by plain `int` dispatch. Three rules for that registry, and for `_STRICT_BOOLEANS` / `_ENV_OVERRIDE_SKIP` alongside it:

- **One named function where both paths parse the same setting** (`_parse_max_content_length`). Where the two genuinely differ, say why in the docstring: `_parse_ssh_port` falls back to the default because the class body has nothing else to keep, while the registry uses `require_tcp_port` so a bad override is reported rather than silently changing the port. The range itself is still written once, in `require_tcp_port`, which `parse_tcp_port` wraps. Don't "fix" that asymmetry — it is the difference between having a declared value to keep and not.
- **Key every registry by the attribute name.** `_ENV_PARSERS`, `_STRICT_BOOLEANS`, `_ENV_ALIASES`, `_ENV_OVERRIDE_SKIP` and `_ENV_NAME_UNREAD` are all keyed by attribute. For every one but `_ENV_NAME_UNREAD` the variable is then resolved through `_env_name_for` at lookup time and used only in messages; `_ENV_NAME_UNREAD` reads the attribute name directly, because a setting listed there has no alias by definition — see [the descriptor rules below](#the-loop-walks-the-mro-and-skips-derived-settings). Keying one by the *variable* would pass the guard tests and never fire for the one setting that has an alias.
- **Keys are strings, so nothing binds them to the attribute.** A rename leaves a dead entry that silently falls back to type dispatch — or, in `_STRICT_BOOLEANS`, downgrades a refusal to a warning; or, in `_ENV_OVERRIDE_SKIP`, starts accepting env strings for a derived attribute. `test_every_env_parser_names_a_real_setting`, `test_every_strict_boolean_names_a_real_boolean_setting`, `test_every_env_override_skip_names_a_real_setting`, `test_every_unread_name_is_a_descriptor_backed_setting` and `test_every_registry_is_keyed_the_way_it_is_looked_up` are what catch it.

#### `_ENV_ALIASES` where the variable isn't named after the attribute

Every setting that reads a variable at all reads one named after its attribute, which is right for all of them but `DEBUG`: it is fed by `FLASK_DEBUG`, because a bare `DEBUG` is the development knob (below). `USAGE_RECORDING_ACTIVE` is the other departure and is not an alias — it reads no variable of its own at all; see [the descriptor rules below](#the-loop-walks-the-mro-and-skips-derived-settings). `_ENV_ALIASES` maps the attribute to the variable that owns it and `_env_name_for` is the single reader, so the aliased spelling is written once. Without it, `DEBUG=true` — what `pnpm flask:start-debug` sets — turned on Flask's debug mode under `FLASK_ENV=production`, which suppresses the catch-all error handler and returns tracebacks. Add an entry here rather than a special case in the loop if another setting ever grows a differently-named variable.

**The two names are deliberate, and both stay.** `FLASK_DEBUG` is Flask's own variable for its debug mode, so it keeps the name every Flask user and `.vscode/launch.json` already know. The bare `DEBUG` variable is not a config setting at all: it is the development knob `pnpm flask:start-debug` sets, read only through `_is_dev_debug_requested()` in `app.py`, and it means debug-level logging plus gunicorn `--reload`. Unlike the attribute, `SERVER_MODE` does not switch it off, so a hosted deployment that sets it still logs at debug level and reloads on file changes: it is for development only. Renaming either would break whoever sets it today, and no single new name would describe what bare `DEBUG` does. Read the name at the call site rather than assuming. (#1922)

#### The loop walks the MRO and skips derived settings

It iterates `reversed(type(self).__mro__)`, so inherited settings on `DefaultConfig` are reachable when `Config()` returns a subclass, and subclass declarations win. Descriptors (`ALLOWED_ORIGINS`, `USAGE_RECORDING_ACTIVE`) are skipped because assigning a raw string would shadow them.

**`USAGE_RECORDING_ACTIVE` is named for the state, not for a variable, and that is settled** (#1921). It is fed by `USAGE_RECORDING_DISABLED` — the opposite polarity — and the attribute is what `PRINT_ENV` and `to_dict` publish, so borrowing the variable's name would publish `true` when recording is off. Don't "fix" the asymmetry by renaming the attribute or by adding a positive-polarity variable: a second opt-out spelling has to be documented in `.env.sample`, honoured in `_is_recording_disabled_by_environment`, and named correctly by the launch banner, forever, to remove an inconsistency that costs one paragraph.

The two descriptors are skipped for the same reason but are not equivalent, and **`_ENV_NAME_UNREAD` is the registry that records which is which**. `ALLOWED_ORIGINS` reads `os.getenv("ALLOWED_ORIGINS")` inside its own `__get__`, so a value set for it is honoured and the silence is right. `USAGE_RECORDING_ACTIVE`'s own name reaches nothing, so `_report_unread_name` warns — the skip branch runs *before* the loop reads the environment, so `_report_ignored_skip` can never cover it. That warning is what pays for the naming decision above: `PRINT_ENV` prints the attribute as `KEY=value` beside settings that really are variables, so copying `USAGE_RECORDING_ACTIVE=false` back out is the obvious mistake to make, and this is the privacy opt-out — failing silently means recording against someone who believes they switched it off. Set in the shell, it is caught in the launching process. Set in a `.env`, it is caught only in the workers: `main()` builds the `Config()` singleton through `_config_after_cli_env` *before* `create_app()` calls `load_dotenv`, so the launcher itself still ignores the value in silence and `PRINT_ENV` still prints it unflagged. Each gunicorn worker re-runs `create_app()` in a fresh process and does warn — but not visibly under `--daemon`. Widening that is the `load_dotenv`-before-`Config()` ordering problem, not this registry's. **The registry's value is a remedy callable, not a variable name, because a name alone cannot carry the polarity:** "set `USAGE_RECORDING_DISABLED` instead" reads as a rename, and an operator carrying their `false` across lands on `USAGE_RECORDING_DISABLED=false` — a recognised boolean that leaves recording on and warns about nothing, turning one loud failure into a loud step followed by a silent one. So the advice depends on the value set, and both directions come from `event_logging.py`: a recognised `true` gets `describe_opt_in(server_mode)`, anything else gets `describe_opt_out(server_mode)` — which owns that sentence for the launch banner too. **Neither may assert the current state.** The loop does not consult the marker file, and a `settings_override` posture never reaches the environment, so any sentence describing the state is wrong for somebody. The helpers therefore state only that recording defaults on and name the environment-selected posture's opt-outs. Keyed by attribute like every other registry, `_ENV_NAME_UNREAD` takes the attribute name directly rather than through `_env_name_for`, because a setting listed here has no alias by definition. `test_the_descriptor_inventory_is_pinned` forces a new descriptor into one camp or the other; the ordinary inventory test excludes descriptors by construction, which is how this went unnoticed.

**The warning is the whole remedy: this deliberately fails open.** `USAGE_RECORDING_ACTIVE=false` is reported and then ignored — recording continues. That is a real residual gap, and it is worth stating why rather than rediscovering it: `_is_recording_disabled_by_environment` *obeys* an unrecognised value for its own variable, on the reasoning that the cost of honouring a typo is one missing data point and the cost of ignoring it is recording against an explicit request, so the opposite choice here is a genuine asymmetry. The asymmetry is the point. Honouring `USAGE_RECORDING_ACTIVE=false` would make it a second working opt-out spelling, which is what #1921 settled against — it would need honouring in `_is_recording_disabled_by_environment`, keeping in step with the launch banner, and an answer for why `PRINT_ENV` publishes a name that is half a control. The accepted cost is the operator who never sees stderr — a daemonised gunicorn, a container whose stdout is dropped — who stays recorded after making exactly this mistake. Revisit if that operator turns up; don't quietly "fix" it into an opt-out on the strength of the neighbouring function alone.

The remedy sentences are advice, so they must not be able to *stop* the app: both resolve the marker path, and `Path.home()` raises `RuntimeError` when HOME is unset and the uid is absent from passwd. `_nameable_marker_path` swallows that and the marker clause drops, which is also the truthful reading — with no resolvable home there is nowhere for the marker to live, so the variable really is the only control left. Building the advice eagerly inside the override loop had turned a variable that configures nothing into a failure to start for an arbitrary-uid container with `APP_DATA_DIRECTORY` set (`test_the_advice_survives_a_home_directory_that_cannot_be_resolved`).

Everything else the loop leaves alone is named in one of three frozensets, unioned into **`_ENV_OVERRIDE_SKIP`** at the point of use. They have different lifetimes, so a maintainer adding a setting can tell which rule applies:

- **`_ENV_OVERRIDE_DERIVED`** — computed from other settings or the filesystem, and rebuilt as a group by `recompute_derived_settings()`. A string-typed one (`GUNICORN_BIND`, `SQLALCHEMY_DATABASE_URI`, `APPLICATION_DIR`) would otherwise accept an env string and diverge from its parents; `Path` / `dict` ones are also declined by `_coerce_env_value` as a backstop.
- **`_ENV_OVERRIDE_CONSTANTS`** — structural values the app is built around. Changing one is a code change.
- **`_ENV_OVERRIDE_UNCONFIGURED`** — deployment knobs whose answer today is "no", not "never" (the two `SESSION_COOKIE_*` settings, `PRINT_ENV`). This is the group to revisit first; moving one out is a one-line change plus a class-body `os.getenv`.

A variable naming a skipped setting is reported through `_report_ignored_skip` rather than dropped in silence — for a hand-maintained list, an inert variable is otherwise indistinguishable from a typo in its name.

**`recompute_derived_settings()` is the single owner of the derived group.** It runs at the end of the override loop and from `main()`'s `--tt_metal_home` handling, rebuilding `APP_DATA_DIRECTORY`, `REPORT_DATA_DIRECTORY`, `LOCAL_`/`REMOTE_DATA_DIRECTORY`, `SQLALCHEMY_DATABASE_URI` and `GUNICORN_BIND` together. Add a derivation there, not at a call site: the bug it exists to prevent is a new `TT_METAL_HOME` serving reports from `$TT_METAL_HOME/generated` while the database stays on the import-time tree.

`create_app` runs `load_dotenv` *before* `Config()`, but the class body already ran at import — so a `.env` value that was absent at import only takes effect because the override loop revisits it. That includes `SERVER_MODE`. The two `load_dotenv` calls don't even read the same file (`settings.py` searches from the working directory, `create_app` targets `backend/.env`), which is exactly how the two reads come to differ. `APP_DATA_DIRECTORY` and `REPORT_DATA_DIRECTORY` stay out of the loop but are still honoured — `recompute_derived_settings` reads them with the same precedence the class body gives them (`_RECOMPUTE_HONOURS` marks them, so they don't draw the ignored-variable warning), and rebuilds their children around whichever value wins.

`test_every_env_override_skip_names_a_real_setting` catches a dead skip entry after a rename. `test_the_settings_inventory_is_pinned` catches the other direction — it asserts `vars(DefaultConfig)` partitions exactly into `_OVERRIDABLE_SETTINGS` and `_ENV_OVERRIDE_SKIP`, so a new attribute that nobody classified fails rather than silently becoming env-overridable. Update that inventory when you add a setting; it is the forced decision, not busywork. An overridable setting needs a second decision as well — pinned away from the environment for the test fixtures, or deliberately inherited — which `test_the_test_fixtures_pin_every_env_reachable_setting` forces; see [the pytest section](#backend-pytest--the-shared-client-fixture).

### Domain exceptions live in `exceptions.py`

When raising or catching application errors, use the dedicated classes:

- `RemoteConnectionException` and `AuthenticationFailedException` for SSH-flavoured failures (they carry HTTP status as a property).
- `DataFormatError`, `InvalidReportPath`, `InvalidProfilerPath` for content/structure problems.
- `DatabaseFileNotFoundException`, `PerformanceReportFilesNotFoundException`, `RemoteFileReadException` for specific not-found cases.
- `ReportDatabaseNeedsRecovery` for a report database left part-way through a write (409).
- `ReportDatabaseRefused` (409) and `ReportQueryDeadlineExceeded` (503) for a report database `read_only_connection` will not read; both are raised there, not by callers.
- `DescriptorTooLarge` for a cluster or mesh descriptor past the hosted cap (413). It and `NPEManifestTooLarge` are `FileTooLarge`s, raised by `read_capped`.

Don't `raise Exception("...")` — there's an existing class for almost every case.

### Hosted reads of captured graphs are measured first

Parsing a captured graph takes many times its text in memory, and a route that reads every graph at a rank takes time in step with their total. So under `SERVER_MODE` each route that reads `captured_graph` first calls `_hosted_graph_refusal` (`views.py`) with the filters its read uses, or wider ones (the allocation failures measure the rank they read part of). A route that keeps its refusals with its answers, as `/api/l1-peak` does, calls `_hosted_graph_refusal_message` on a miss instead and keeps the 413.

- It measures the graphs' bytes and rows in one SQL pass (`query_captured_graph_extent`), bytes since SQLite counts a text's characters only up to its first NUL, and answers 413 past `MAX_HOSTED_CAPTURED_GRAPH_BYTES` in all, past `MAX_HOSTED_CAPTURED_GRAPH_ROWS` rows, or past the summaries' `MAX_GRAPH_LENGTH` in any one graph. Rows are bounded apart from bytes because a read holds every row whatever its graph: a report of empty graphs passes the byte bound and still costs memory in step with its rows. They are counted even where the table has no `captured_graph` column, since the reads still take such a table row by row. Where SQLite has `octet_length` (3.43 and later) the measure loads no graph; before that it loads each once.
- The measure and every graph read scan the table itself (`captured_graph NOT INDEXED`), so the measure counts exactly the rows the read returns.
- The measure is kept per query for the connection's life, so where the agent's own `MAX_CAPTURED_GRAPH_BYTES` bound (`ensure_graph_readable`) asks with the same filters, as for circular buffers and the L1 peak, it adds no second pass. The allocation failures measure again per batch of operations they read.
- A `captured_graph` column `PRAGMA table_info` doesn't list is never measured, only its rows counted: reads take it as empty. A generated one, which `table_info` also leaves out, never gets that far: `read_only_connection` refuses any database holding one, as its expression could cost more than any read.
- The memory report upload measures the saved database by its largest rank, since a read holds one rank, or whole where reads are not scoped to one, and discards a report past any bound. Each bound takes its own largest rank: the rank with the most rows need not hold the most graph. Each rank is measured in one SQL statement, under the read's deadline, grouped by the column's own type and collation as a read's `rank = ?` matches it, so ranks a read takes as one are measured as one. It sorts only each rank and its graph's byte count, never a graph, and a report holding no graph bytes has only its rows counted. It opens the database read-only and immutable (`read_only_connection`), so nothing is written beside it, unless a `-wal` came with it: then the WAL's rows are read as the reads will read them, and the index SQLite makes beside it is removed.
- `test_no_other_hosted_route_reads_a_captured_graph` walks the URL map under `SERVER_MODE` and fails on a GET route that reads graphs through `DatabaseQueries` without the guard. A new route that reads graphs calls the guard before its read and joins `_ROUTES` in that test module.

Local installs keep the agent's bound where a read had it.

---

## Startup requirements

A **startup requirement** is a condition on an operator-supplied value that has already parsed — a predicate over the resolved config, checked after `Config` is built. They are declared as data in `backend/ttnn_visualizer/startup_requirements.py`, not as `raise` statements in `create_app`, and `docs/src/startup-requirements.md` is the operator-facing copy.

### What the registry does not cover

Settings that fail while they are being *parsed* are outside it, and the registry cannot reach them: they raise inside `Config.__init__`, before `create_app` exists to apply anything. Two do this today — a value in `_STRICT_BOOLEANS` (currently `SERVER_MODE` alone) that is not a recognised boolean, and a `MAX_CONTENT_LENGTH` that is not a positive byte count.

**They are the same class of change, with none of the controls.** Adding a name to `_STRICT_BOOLEANS` makes a previously-acceptable operator configuration fatal at import — #2004 exactly — and every test in `test_startup_requirements.py` passes, because nothing in the registry describes it. There is no staging, no preflight entry and no release-diff row.

So when you tighten one of those parses, do by hand what the registry would have done: say so in `docs/src/startup-requirements.md`, and satisfy yourself that every deployment already supplies a value the new parse accepts, because no test here will tell you. Prefer keeping the parse lenient and expressing the condition as a registry entry, which is the only route that gets a rollout window. `--check-config` still exits non-zero for a parse failure, so a deploy gate reading the exit code needs no special case — it simply reports them differently from a registry finding.

### Why this class of change is not testable here

Our suites verify that a validator behaves correctly *given an input*. The input comes from a deployment's environment, which lives outside this repository, so CI supplies its own conforming value and passes no matter what real deployments hold. **A change that makes a previously-acceptable operator configuration fatal is therefore invisible to CI by construction**, and no amount of test coverage fixes that.

That is not hypothetical. `v0.102.0` added the hosted `SECRET_KEY` check with five direct tests, a docs-parity test, and the whole backend suite already running in hosted posture. Every test passed, before and after. Hosted deployments provisioned before the requirement existed did not satisfy it, every gunicorn worker raised at import, and systemd restart-looped ~27 times before anyone noticed (#2004).

### The rollout convention

New requirements ship staged. Set `enforced_from` to a **later release** than the one you are introducing the requirement in, unless you can show every deployment that exists today already complies. Until that release, a non-complying environment starts and logs a warning on every boot, which is the window operators need to change a value provisioned elsewhere.

`introduced_in` and `enforced_from` being equal is a deliberate, reviewable claim that no deployment needs to change — not the default.

Both fields must be an exact `MAJOR.MINOR.PATCH`; `StartupRequirement.__post_init__` refuses anything else at import. The version comparison is deliberately lenient about the *running* version, so a local `0.103.0.dev1` build compares as the release it precedes — but applied to registry metadata that leniency decides whether a requirement is fatal without saying so. An `enforced_from` of `next` parses to nothing and enforces immediately; `1.x.0` truncates to `1` and compares as `1.0.0`. Failing closed is right for a version read at runtime, and wrong for a literal in this file.

### The question review has to ask

Documentation does not substitute for it: the `v0.102.0` requirement was documented in three files, with rationale. What review did not ask was:

> **Does every deployment that exists today already satisfy this?**

You cannot answer it from the diff or from CI. Answering it means checking the environments — and `ttnn-visualizer --check-config` is how, run against the target environment before the deploy replaces the running service.

### What a change here touches

Adding or tightening a requirement fails two tests until you update them, and that is the mechanism, not friction to route around:

| File | Why it fails |
|---|---|
| `tests/test_startup_requirements.py` | Pins the registry's metadata *and* each checker's behaviour against literals. Its failure message is the question above. |
| `tests/test_startup_requirements_docs_parity.py` | Pins `docs/src/startup-requirements.md` to the registry, and the rollout rule to both `AGENTS.md` and this file, so the operator-facing text changes in the same commit. |

**Metadata is not the requirement.** `_PINNED_REGISTRY` pins `env_vars`, `hosted_only`, `summary`, `remedy` and both release fields; `_PINNED_BEHAVIOUR` pins what each checker accepts and rejects, as literal inputs. Without the second, a validator can be tightened while every copied field stays byte-identical — the pin passes, docs parity passes, and the release diff stays silent, which is the guarantee this whole section claims to provide. Every registered requirement must appear in both.

**Thresholds that carry a policy decision need at least one test pinning the literal value.** Every `SECRET_KEY` case was written as `"x" * MIN_HOSTED_SECRET_KEY_BYTES`, so when #2003 changed the constant, none of them failed. A test derived from the constant under test cannot detect a change to it.

**The release PR reports enforcement boundaries, not just row edits.** `scripts/startup_requirements_diff.py` compares the documented table *and* the release version at each ref. A requirement staged in `1.0.0` with `enforced_from: 2.0.0` has an identical row on both sides; the release that bumps the version to `2.0.0` is the one it starts refusing boots on, and it is announced under **Now enforced** with nothing in the diff to trigger it.
