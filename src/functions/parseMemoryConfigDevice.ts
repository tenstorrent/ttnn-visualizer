// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { DeviceMemoryConfig, NdShardSpec, ShardSpec, TensorMemoryLayout } from '../model/MemoryConfig';
import { CoreRange, stripEnum, toReadableCoreRangeSet } from './formatting';

const CLOSER_BY_OPENER: Record<string, string> = { '(': ')', '{': '}', '[': ']' };
const CLOSERS = new Set(Object.values(CLOSER_BY_OPENER));
const QUOTE = '"';
const ESCAPE = '\\';

const NO_SHARD_SPEC = 'std::nullopt';
const MEMORY_CONFIG_PREFIX_PATTERN = /^(?:tt::tt_metal::)?MemoryConfig\(/;
const MEMORY_LAYOUT_PATTERN = /^memory_layout=([A-Za-z_:]+)/;
const BUFFER_TYPE_PATTERN = /(?:^|,)buffer_type=([A-Za-z0-9_:]+)/;
const SHARD_SPEC_MARKER = 'shard_spec=ShardSpec{';
const ND_SHARD_SPEC_MARKER = 'nd_shard_spec={';
const GRID_MARKER = 'grid=[';
const SHARD_SHAPE_PATTERN = /shape=\[(\d+),\s*(\d+)\]/;
const SHARD_ORIENTATION_PATTERN = /orientation=ShardOrientation::(\w+)/;
// One core range, matched without its own closing brace, which the printer omits.
const CORE_RANGE_PATTERN = /\{\s*"start":\s*\{"x":(\d+),"y":(\d+)\},\s*"end":\s*\{"x":(\d+),"y":(\d+)\}/g;

// No older grid holds a brace, so `[^{}]*` keeps each search linear. Mirrored by the same grid fragment in
// `SHARD_SPEC_PATTERN` in backend/ttnn_visualizer/utils.py; change both.
const OLDER_GRID_SOURCE = String.raw`grid=\{(\[[^{}]*\])\}`;
// The older printer's forms: `ShardSpec(grid={[(x=0,y=0) - (x=7,y=7)]},shape={1600, 96},...)` and
// `NdShardSpec(shard_shape=Shape([1600, 96]),grid={[...]},orientation=...[,shard_distribution_strategy=...])`.
const OLDER_SHARD_SPEC_PATTERN = new RegExp(
    String.raw`shard_spec=ShardSpec\((?:${OLDER_GRID_SOURCE},?)?(?:shape=\{(\d+), (\d+)\},?)?(?:orientation=ShardOrientation::([A-Za-z_]+),?)?(?:halo=(\d+),?)?(?:mode=ShardMode::([A-Z_]+),?)?(?:physical_shard_shape=std::([A-Za-z_]+),?)?`,
);
const OLDER_ND_SHARD_SPEC_MARKER = 'nd_shard_spec=NdShardSpec(';
const OLDER_ND_SHARD_SHAPE_PATTERN = /shard_shape=Shape\(\[([\d,\s]+)\]\)/;
const OLDER_GRID_PATTERN = new RegExp(OLDER_GRID_SOURCE);
const SHARD_DISTRIBUTION_STRATEGY_PATTERN = /shard_distribution_strategy=ShardDistributionStrategy::(\w+)/;
// One core range of the older printer's grid, e.g. `[(x=0,y=0) - (x=7,y=7)]`.
const OLDER_CORE_RANGE_PATTERN = /\(x=(\d+),y=(\d+)\)\s*-\s*\(x=(\d+),y=(\d+)\)/g;

/**
 * The text from the bracket at `openIndex` through its matching closer, or null when it
 * never closes. Tracks `()`, `{}` and `[]` together and skips quoted strings, because the
 * JSON grids inside a memory config carry braces of their own.
 *
 * A closer for a bracket further down closes the ones left open above it, as HTML does an
 * unclosed tag: tt-metal's `operator<<(const ShardSpec&)` leaves every core range one `}`
 * short (`[{"start":{...},"end":{...}]`), and a strict match would reject every sharded config
 * it prints. A closer that matches nothing still makes the span invalid.
 */
export const getBalancedSpan = (text: string, openIndex: number): string | null => {
    if (!(text[openIndex] in CLOSER_BY_OPENER)) {
        return null;
    }

    const expectedClosers: string[] = [];
    let isInString = false;

    for (let index = openIndex; index < text.length; index++) {
        const char = text[index];

        if (isInString) {
            if (char === ESCAPE) {
                index++;
            } else if (char === QUOTE) {
                isInString = false;
            }
        } else if (char === QUOTE) {
            isInString = true;
        } else if (char in CLOSER_BY_OPENER) {
            expectedClosers.push(CLOSER_BY_OPENER[char]);
        } else if (CLOSERS.has(char)) {
            const matchIndex = expectedClosers.lastIndexOf(char);
            if (matchIndex === -1) {
                return null;
            }
            expectedClosers.length = matchIndex;
            if (expectedClosers.length === 0) {
                return text.slice(openIndex, index + 1);
            }
        }
    }

    return null;
};

/** The balanced span opened by the last character of `marker`, where `marker` first appears. */
const getSpanAfter = (text: string, marker: string): string | null => {
    const markerIndex = text.indexOf(marker);
    return markerIndex === -1 ? null : getBalancedSpan(text, markerIndex + marker.length - 1);
};

const isCoordinate = (value: unknown): value is { x: number; y: number } =>
    typeof value === 'object' &&
    value !== null &&
    typeof (value as { x: unknown }).x === 'number' &&
    typeof (value as { y: unknown }).y === 'number';

const isCoreRangeList = (value: unknown): value is CoreRange[] =>
    Array.isArray(value) &&
    value.every(
        (range) =>
            typeof range === 'object' &&
            range !== null &&
            isCoordinate((range as CoreRange).start) &&
            isCoordinate((range as CoreRange).end),
    );

const parseJson = (text: string): unknown => {
    try {
        return JSON.parse(text);
    } catch {
        return null;
    }
};

/**
 * A shard grid as readable ranges, or as written when no range reads, so it is never lost.
 * Read by pattern, not `JSON.parse`, because the printer leaves each range one `}` short.
 */
const getReadableGrid = (gridText: string): string => {
    const ranges: CoreRange[] = [...gridText.matchAll(CORE_RANGE_PATTERN)].map((match) => ({
        start: { x: Number(match[1]), y: Number(match[2]) },
        end: { x: Number(match[3]), y: Number(match[4]) },
    }));
    return ranges.length > 0 ? toReadableCoreRangeSet(ranges) : gridText;
};

/**
 * The older printer's grid in the notation the newer one reads as, `(0,0) – (7,7)`, so a grid
 * reads the same whatever the report's age. One it cannot read comes back as written, as the
 * backend's `_readable_grid` does.
 */
const getReadableOlderGrid = (grid: string): string => {
    const ranges: CoreRange[] = [...grid.matchAll(OLDER_CORE_RANGE_PATTERN)].map((match) => ({
        start: { x: Number(match[1]), y: Number(match[2]) },
        end: { x: Number(match[3]), y: Number(match[4]) },
    }));
    return ranges.length > 0 ? toReadableCoreRangeSet(ranges) : grid;
};

/**
 * The older printer's first `shard_spec=ShardSpec(...)` in `text`, or null unless it has the grid, shape and orientation
 * the backend's pattern requires. Shared with `parseMemoryConfig`, whose TT-NN arguments print this form too.
 */
export const parseOlderShardSpec = (text: string): ShardSpec | null => {
    const match = text.match(OLDER_SHARD_SPEC_PATTERN);
    if (!match || match[1] === undefined || match[2] === undefined || match[4] === undefined) {
        return null;
    }

    return {
        grid: getReadableOlderGrid(match[1]),
        shape: [parseInt(match[2], 10), parseInt(match[3], 10)],
        orientation: match[4],
        halo: match[5] !== undefined ? parseInt(match[5], 10) : undefined,
        mode: match[6],
        physical_shard_shape: match[7],
    };
};

const parseShardSpec = (body: string): ShardSpec | null => {
    const shardSpecText = getSpanAfter(body, SHARD_SPEC_MARKER);
    if (shardSpecText === null) {
        return parseOlderShardSpec(body);
    }

    const gridText = getSpanAfter(shardSpecText, GRID_MARKER);
    const shapeMatch = shardSpecText.match(SHARD_SHAPE_PATTERN);
    const orientationMatch = shardSpecText.match(SHARD_ORIENTATION_PATTERN);

    return {
        grid: gridText !== null ? getReadableGrid(gridText) : undefined,
        shape: shapeMatch ? [Number(shapeMatch[1]), Number(shapeMatch[2])] : undefined,
        orientation: orientationMatch?.[1],
    };
};

const parseOlderNdShardSpec = (body: string): NdShardSpec | null => {
    const text = getSpanAfter(body, OLDER_ND_SHARD_SPEC_MARKER);
    const shapeMatch = text?.match(OLDER_ND_SHARD_SHAPE_PATTERN);
    const gridMatch = text?.match(OLDER_GRID_PATTERN);
    const orientationMatch = text?.match(SHARD_ORIENTATION_PATTERN);
    if (!shapeMatch || !gridMatch || !orientationMatch) {
        return null;
    }

    return {
        shard_shape: shapeMatch[1].split(',').map(Number),
        grid: getReadableOlderGrid(gridMatch[1]),
        orientation: orientationMatch[1],
        shard_distribution_strategy: text?.match(SHARD_DISTRIBUTION_STRATEGY_PATTERN)?.[1],
    };
};

const parseNdShardSpec = (body: string): NdShardSpec | null => {
    if (!body.includes(ND_SHARD_SPEC_MARKER)) {
        return parseOlderNdShardSpec(body);
    }

    const ndShardSpecText = getSpanAfter(body, ND_SHARD_SPEC_MARKER);
    const value = ndShardSpecText !== null ? parseJson(ndShardSpecText) : null;
    if (typeof value !== 'object' || value === null) {
        return null;
    }

    const {
        shard_shape: shardShape,
        grid,
        orientation,
        shard_distribution_strategy: strategy,
    } = value as Record<string, unknown>;
    const isShardShape = Array.isArray(shardShape) && shardShape.every((size) => typeof size === 'number');

    if (!isShardShape || !isCoreRangeList(grid) || typeof orientation !== 'string' || typeof strategy !== 'string') {
        return null;
    }

    return {
        shard_shape: shardShape,
        grid: toReadableCoreRangeSet(grid),
        orientation: stripEnum(orientation),
        shard_distribution_strategy: stripEnum(strategy),
    };
};

/**
 * One device-side `MemoryConfig(...)`, as a device operation's arguments print it, or null
 * when the text is not a whole, balanced one with a memory layout and a buffer type. Pass
 * the config alone: a params struct or tensor that holds one is split first, by
 * `parseDeviceOperationArgument`.
 */
export const parseMemoryConfigDevice = (input: string): DeviceMemoryConfig | null => {
    const text = input.trim();
    const prefixMatch = text.match(MEMORY_CONFIG_PREFIX_PATTERN);
    if (!prefixMatch) {
        return null;
    }

    const openIndex = prefixMatch[0].length - 1;
    const span = getBalancedSpan(text, openIndex);
    if (span === null || openIndex + span.length !== text.length) {
        return null;
    }

    const body = span.slice(1, -1);
    const memoryLayout = body.match(MEMORY_LAYOUT_PATTERN)?.[1];
    const bufferType = body.match(BUFFER_TYPE_PATTERN)?.[1];
    if (!memoryLayout || !bufferType) {
        return null;
    }

    const config: DeviceMemoryConfig = {
        memory_layout: memoryLayout as TensorMemoryLayout,
        buffer_type: stripEnum(bufferType),
        shard_spec: parseShardSpec(body) ?? NO_SHARD_SPEC,
    };
    const ndShardSpec = parseNdShardSpec(body);
    if (ndShardSpec) {
        config.nd_shard_spec = ndShardSpec;
    }

    return config;
};
