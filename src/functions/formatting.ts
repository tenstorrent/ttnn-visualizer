// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { BINARY_SIZE_UNITS, formatSize } from './math';
import { TensorMemoryLayout } from '../model/MemoryConfig';
import { SshConfigHost } from '../model/SshConfigHost';

export const toReadableShape = (input: string) => {
    const match = input.match(/(?:Shape|torch\.Size)\((\[.*\])\)/);
    if (!match) {
        return input;
    }
    return match[1];
};

/** One core range of a device-side shard grid, as the JSON in `ShardSpec{grid=[...]}` writes it. */
export interface CoreRange {
    start: { x: number; y: number };
    end: { x: number; y: number };
}

/**
 * A shard grid as `(0,0) – (3,0)`, one core as `(0,0)`, ranges joined by `, `. Mirrored by
 * `_readable_grid` in `backend/ttnn_visualizer/utils.py`, whose grids reach the tensor panels;
 * change both.
 */
export const toReadableCoreRangeSet = (ranges: CoreRange[]) =>
    ranges
        .map(({ start, end }) =>
            start.x === end.x && start.y === end.y
                ? `(${start.x},${start.y})`
                : `(${start.x},${start.y}) – (${end.x},${end.y})`,
        )
        .join(', ');

export const toReadableType = (input: string) => {
    return toShortTypeLabel(stripEnum(input));
};

export const toReadableLayout = (input: TensorMemoryLayout | string) => {
    // TODO: we may want to consider getting rid of uppercase and underscores in the future
    return stripEnum(input); // .toLowerCase().replaceAll('_', '-');
};

export const capitalizeString = (input: string) => {
    return input.charAt(0).toUpperCase() + input.slice(1).toLowerCase();
};

/** The last segment of a POSIX or Windows path: `/m/models/resnet.py` reads `resnet.py`. */
export const getPathBasename = (path: string): string => path.split(/[\\/]/).pop() ?? path;

/**
 * `<label> (<file identifier>)`, or the label alone when the operation has no file identifier:
 * `operationFileIdentifier` is `''` when its trace has no frame or its call site names no file.
 */
export const formatOperationLabel = (label: string, fileIdentifier: string | undefined): string =>
    fileIdentifier ? `${label} (${fileIdentifier})` : label;

/** "12 ttnn.add", with the call site on multi-file reports. */
export const formatOperationIdLabel = (id: number, name: string, fileIdentifier: string | undefined): string =>
    formatOperationLabel(`${id} ${name}`, fileIdentifier);

export const stripEnum = (v: string) => {
    if (!v) {
        return v;
    }
    const str = v.toString();
    const parsed = str.split(/::|\./);

    return parsed[parsed.length - 1] || str;
};

const TYPE_LABELS: Record<string, string> = {
    UINT8: 'u8',
    UINT16: 'u16',
    INT32: 'i32',
    UINT32: 'u32',
    FLOAT32: 'f32',
    BFLOAT16: 'bf16',
    BFLOAT8_B: 'bf8',
    BFLOAT4_B: 'bf4',
};

const toShortTypeLabel = (input: string) => {
    const key = stripEnum(input);
    if (!key) {
        return input;
    }
    // Own keys only: the name is the report's, and `constructor` or `__proto__` would
    // otherwise read something off `Object.prototype` that is not a string.
    return Object.hasOwn(TYPE_LABELS, key) ? TYPE_LABELS[key] : key.toLowerCase();
};

const SHORT_SHA_LENGTH = 7;
const GIT_WEB_PROTOCOLS: ReadonlySet<string> = new Set(['http:', 'https:']);
// An abbreviated or full object name, SHA-1 or SHA-256. It becomes a path segment of the link.
const GIT_SHA_PATTERN = /^[0-9a-f]{4,64}$/i;

export const formatShortSha = (sha: string): string => sha.slice(0, SHORT_SHA_LENGTH);

export const stripGitRemoteSuffix = (url: string): string => url.replace(/\.git$/, '');

/**
 * A report's git remote as a web address, or null when it is not one a commit link can be built on.
 *
 * The remote is the report's own claim, so the link it becomes can point anywhere. Only `http(s)`
 * is a page to open, and a remote carrying credentials is refused: `https://github.com@evil.example/`
 * reads as GitHub and goes to the host after the `@`.
 */
const parseGitWebRemote = (gitUrl: string): URL | null => {
    let remote: URL;
    try {
        remote = new URL(gitUrl);
    } catch {
        return null;
    }

    if (!GIT_WEB_PROTOCOLS.has(remote.protocol) || remote.username !== '' || remote.password !== '') {
        return null;
    }

    return remote;
};

/**
 * The host a commit link built on this remote opens, as the browser will resolve it (an
 * internationalised name in its `xn--` form), so it can be shown beside the link.
 */
export const getGitRemoteHost = (gitUrl: string): string | null => parseGitWebRemote(gitUrl)?.host ?? null;

export const buildGitCommitUrl = (gitUrl: string, gitSha: string): string | null => {
    const remote = parseGitWebRemote(gitUrl);
    if (!remote || !GIT_SHA_PATTERN.test(gitSha)) {
        return null;
    }

    // Rebuilt from the origin and path, so a query or fragment on the remote cannot swallow the commit.
    const repositoryPath = stripGitRemoteSuffix(remote.pathname.replace(/\/+$/, ''));

    return `${remote.origin}${repositoryPath}/commit/${gitSha}`;
};

/**
 * Human-readable nanosecond formatter — picks the largest unit that still
 * yields a reasonable mantissa (ns → µs → ms → s).
 *
 * Zero, negative, and non-finite input collapse to `'0 ns'` so callers can
 * use this in legends/labels without guarding upstream.
 *
 * Numeric formatting goes through `formatSize` so we get locale-aware
 * separators and consistent fraction-digit handling across the codebase.
 * `Intl.NumberFormat` doesn't sanction `nanosecond`/`microsecond` as unit
 * identifiers yet, so we keep the unit suffix as a literal string instead
 * of using `formatUnit` for some tiers only — uniform formatting beats a
 * half-and-half split.
 */
export const formatDuration = (ns: number): string => {
    if (!Number.isFinite(ns) || ns <= 0) {
        return '0 ns';
    }
    if (ns < 1_000) {
        return `${formatSize(ns, 0)} ns`;
    }
    if (ns < 1_000_000) {
        return `${formatSize(ns / 1_000, 1)} µs`;
    }
    if (ns < 1_000_000_000) {
        return `${formatSize(ns / 1_000_000, 2)} ms`;
    }
    return `${formatSize(ns / 1_000_000_000, 2)} s`;
};

// One decimal, since whole percents print 0% for a short op on a large graph.
export const formatShareOfTotal = (part: number, total: number): string =>
    `${(total > 0 ? (part / total) * 100 : 0).toFixed(1)}%`;

const SMALLEST_SHOWN_SHARE_PERCENT = 0.1;

// A share that still took time reads as under the smallest step rather than as 0.0%.
export const formatNonZeroShareOfTotal = (part: number, total: number): string => {
    const percent = total > 0 ? (part / total) * 100 : 0;

    return percent > 0 && percent < SMALLEST_SHOWN_SHARE_PERCENT
        ? `<${SMALLEST_SHOWN_SHARE_PERCENT}%`
        : formatShareOfTotal(part, total);
};

const BINARY_UNIT_EXPONENT_STEP = 10;

/** 2^exponent bytes, exact: `formatMemorySize` prints 2^20 as "1.00 MiB", which reads as rounded. */
export const formatPowerOfTwoBytes = (exponent: number): string => {
    const unitIndex = Math.min(Math.floor(exponent / BINARY_UNIT_EXPONENT_STEP), BINARY_SIZE_UNITS.length - 1);

    return `${formatSize(2 ** (exponent - unitIndex * BINARY_UNIT_EXPONENT_STEP))} ${BINARY_SIZE_UNITS[unitIndex]}`;
};

/** The half-open range [2^exponent, 2^(exponent + 1)) one log2 size bucket covers. */
export const formatPowerOfTwoBytesRange = (exponent: number): string =>
    `${formatPowerOfTwoBytes(exponent)} – ${formatPowerOfTwoBytes(exponent + 1)}`;

/**
 * Plotly reads hover and label text as pseudo-HTML, and operation names can carry C++ template brackets.
 * Only for text handed to Plotly: it is not an HTML or attribute escaper.
 */
export const escapePlotlyText = (text: string): string =>
    text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');

/**
 * Report text written into a Plotly `hovertemplate` itself rather than passed as `customdata`.
 *
 * A template also reads `%{…}` as a field of the hovered point, so an op code spelt
 * `%{data.name}` would show that field instead of itself. A numeric reference for the brace:
 * Plotly substitutes fields before it decodes references, and decodes only some named ones.
 */
export const escapePlotlyTemplateText = (text: string): string => escapePlotlyText(text).replaceAll('{', '&#123;');

/** Remote folder sync timestamps are Unix epoch seconds. */
export const getUTCFromEpoch = (epoch: number): Date => new Date(epoch * 1000);

/** Dropdown label for a `~/.ssh/config` alias, disambiguated by its HostName. */
export const getSshConfigHostLabel = (host: SshConfigHost): string =>
    host.hostName ? `${host.host} — ${host.hostName}` : host.host;

export const getCoreCountText = (numCores: number): string => `${numCores} ${numCores === 1 ? 'core' : 'cores'}`;

export const getOpCountText = (opCount: number): string => `${opCount} ${opCount === 1 ? 'op' : 'ops'}`;

/** A node grid as "columns x rows", the way SoC descriptors size it. */
export const formatGridSize = (grid: { x_size: number; y_size: number }): string => `${grid.x_size}x${grid.y_size}`;

/** Several grids, as "11x8 and 12x19". */
export const formatGridSizes = (grids: { x_size: number; y_size: number }[]): string =>
    grids.map(formatGridSize).join(' and ');

/** What an arch's baked descriptors are sized, as "descriptor is 10x12" or "descriptors are 11x8 and 12x19". */
export const describeBakedGrids = (grids: { x_size: number; y_size: number }[]): string =>
    `${grids.length === 1 ? 'descriptor is' : 'descriptors are'} ${formatGridSizes(grids)}`;

// The CB legend row and the pressure modal both spell out these multipliers.
// Written twice, they drifted on pluralisation; callers keep their own gating,
// which genuinely differs, and share only the wording. #1844
export const getCoreCountLabel = (numCores: number): string => `x ${getCoreCountText(numCores)}`;

export const getDeviceCountLabel = (deviceCount: number): string =>
    `x ${deviceCount} ${deviceCount === 1 ? 'device' : 'devices'}`;
