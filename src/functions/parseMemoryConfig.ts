// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { MemoryConfig, MemoryKeys, ShardSpec, TensorMemoryLayout } from '../model/MemoryConfig';
import { BufferType, toBufferType } from '../model/BufferType';
import { parseMemoryConfigDevice } from './parseMemoryConfigDevice';
import { CoreRange, toReadableCoreRangeSet } from './formatting';

// Anchored at both ends, like the backend's `re.match` with its `$`, so a tensor argument whose
// repr merely contains a memory config is not read as one. Older reports namespace the type.
// `[^\n]*` is Python's `.`, which unlike JavaScript's also takes `\r`, U+2028 and U+2029, and
// `\n?` is Python's `$`, which also allows one trailing newline.
const memoryConfigPattern = /^(?:tt::tt_metal::)?MemoryConfig\(([^\n]*)\)\n?$/;
const bufferTypePattern = /buffer_type=BufferType::([A-Z0-9_]+)/;
const memoryLayoutPattern = /memory_layout=([A-Za-z_:]+)/;
const shardSpecPattern =
    /shard_spec=ShardSpec\((?:grid=\{(\[.*?\])\},?)?(?:shape=\{(\d+), (\d+)\},?)?(?:orientation=ShardOrientation::([A-Za-z_]+),?)?(?:halo=(\d+),?)?(?:mode=ShardMode::([A-Z_]+),?)?(?:physical_shard_shape=std::([A-Za-z_]+),?)?/;

// One core range of the older printer's grid, e.g. `[(x=0,y=0) - (x=7,y=7)]`.
const olderCoreRangePattern = /\(x=(\d+),y=(\d+)\)\s*-\s*\(x=(\d+),y=(\d+)\)/g;

/**
 * The older printer's grid in the notation the device-side parser gives the newer one,
 * `(0,0) – (7,7)`, so a grid reads the same whatever the report's age. One it cannot read
 * comes back as written, as the backend's `_readable_grid` does.
 */
const getReadableOlderGrid = (grid: string | undefined): string | undefined => {
    if (grid === undefined) {
        return undefined;
    }
    const ranges: CoreRange[] = [...grid.matchAll(olderCoreRangePattern)].map((match) => ({
        start: { x: Number(match[1]), y: Number(match[2]) },
        end: { x: Number(match[3]), y: Number(match[4]) },
    }));
    return ranges.length > 0 ? toReadableCoreRangeSet(ranges) : grid;
};

/** What sits inside a raw `MemoryConfig(...)` string, or null if it isn't one, like the backend's `_memory_config_body`. */
const getMemoryConfigBody = (value: string | null | undefined): string | null =>
    value?.match(memoryConfigPattern)?.[1] ?? null;

const parseMemoryConfig = (string: string | null | undefined): MemoryConfig | null => {
    const capturedString = getMemoryConfigBody(string);

    if (capturedString != null) {
        const memoryLayoutMatch = capturedString.match(memoryLayoutPattern);
        const shardSpecMatch = capturedString.match(shardSpecPattern);

        const memoryLayout = memoryLayoutMatch ? memoryLayoutMatch[1] : '';
        const shardSpec: ShardSpec | string = shardSpecMatch
            ? {
                  grid: getReadableOlderGrid(shardSpecMatch[1]),
                  shape: [parseInt(shardSpecMatch[2], 10), parseInt(shardSpecMatch[3], 10)],
                  orientation: shardSpecMatch[4],
                  halo: shardSpecMatch[5] !== undefined ? parseInt(shardSpecMatch[5], 10) : undefined,
                  mode: shardSpecMatch[6],
                  physical_shard_shape: shardSpecMatch[7],
              }
            : // Newer reports print the device-side form, `ShardSpec{grid=[...], ...}`.
              (parseMemoryConfigDevice(string ?? '')?.shard_spec ?? 'std::nullopt');

        return {
            memory_layout: memoryLayout as TensorMemoryLayout,
            shard_spec: shardSpec,
        };
    }

    return null;
};

/**
 * An operation argument with its `parsedValue`, which the operations list and operation details
 * view render key by key: the parsed config when the value is a whole `MemoryConfig(...)`,
 * otherwise null.
 */
export const withParsedMemoryConfig = <Argument extends { value: string }>(
    argument: Argument,
): Argument & { parsedValue: MemoryConfig | null } => ({ ...argument, parsedValue: parseMemoryConfig(argument.value) });

/** Whether a raw argument value is a whole `MemoryConfig(...)`, whatever buffer type it declares. */
export const isMemoryConfigValue = (value: string | null | undefined): value is string =>
    getMemoryConfigBody(value) != null;

/**
 * The buffer type a raw `MemoryConfig(...)` string declares, mirroring the backend's
 * `parse_memory_config_buffer_type`. Kept out of `parseMemoryConfig`, whose result the
 * operations list and operation details view render key by key.
 */
export const getMemoryConfigBufferType = (value: string | null | undefined): BufferType | null =>
    toBufferType(getMemoryConfigBody(value)?.match(bufferTypePattern)?.[1]);

export const MEMORY_CONFIG_HEADERS: Record<MemoryKeys, string> = {
    shard_spec: 'ShardSpec',
    memory_layout: 'MemoryLayout',
    grid: 'CoreRangeSet',
    shape: 'Shape',
    orientation: 'ShardOrientation',
    halo: 'Halo',
    mode: 'Mode',
    physical_shard_shape: 'PhysicalShardShape',
    buffer_type: 'BufferType',
    nd_shard_spec: 'NdShardSpec',
    shard_shape: 'ShardShape',
    shard_distribution_strategy: 'ShardDistributionStrategy',
};

export function getMemoryConfigHeader(key: MemoryKeys) {
    return MEMORY_CONFIG_HEADERS[key];
}

export default parseMemoryConfig;
