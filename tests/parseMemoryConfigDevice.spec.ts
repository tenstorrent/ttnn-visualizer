// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getBalancedSpan, parseMemoryConfigDevice } from '../src/functions/parseMemoryConfigDevice';
import {
    HEIGHT_SHARDED_L1,
    INTERLEAVED_DRAM,
    OLDER_HEIGHT_SHARDED_L1,
    WIDTH_SHARDED_L1_TWO_RANGES,
    makeDeviceTensor,
} from './helpers/deviceOperationArguments';

// Small enough that a read whose cost grows with the square of the length fails in about a second.
const WORST_CASE_LENGTH = 64 * 1024;
// Each sample runs enough reads to take at least this long, well above the timer's resolution and a loaded runner's jitter.
const MIN_SAMPLE_MS = 5;
const TIMED_SAMPLES = 5;
// Four times the input takes four times as long in linear time, 16 in quadratic.
const MAX_LINEAR_GROWTH = 8;

const timeReads = (read: (input: string) => unknown, input: string, reads: number): number => {
    const start = performance.now();
    for (let index = 0; index < reads; index++) {
        read(input);
    }
    return performance.now() - start;
};

/** Holds `read` to linear time by how it grows from a quarter of the length to all of it, as the backend's tests do. */
const expectReadsInLinearTime = (read: (input: string) => unknown, inputOfSize: (size: number) => string) => {
    const quarterInput = inputOfSize(WORST_CASE_LENGTH / 4);
    const wholeInput = inputOfSize(WORST_CASE_LENGTH);
    let reads = 1;
    while (timeReads(read, quarterInput, reads) < MIN_SAMPLE_MS) {
        reads *= 2;
    }

    let quarter = Infinity;
    let whole = Infinity;
    // In turns, so load that comes or goes slows both alike; the fastest of each, since load only ever slows a sample.
    for (let sample = 0; sample < TIMED_SAMPLES; sample++) {
        quarter = Math.min(quarter, timeReads(read, quarterInput, reads));
        whole = Math.min(whole, timeReads(read, wholeInput, reads));
    }

    expect(whole, `a quarter in ${quarter.toFixed(1)} ms, all in ${whole.toFixed(1)} ms`).toBeLessThan(
        MAX_LINEAR_GROWTH * quarter,
    );
};

describe('parseMemoryConfigDevice', () => {
    it('reads a height-sharded L1 config with its nd_shard_spec', () => {
        expect(parseMemoryConfigDevice(HEIGHT_SHARDED_L1)).toEqual({
            memory_layout: 'TensorMemoryLayout::HEIGHT_SHARDED',
            buffer_type: 'L1',
            shard_spec: { grid: '(0,0) – (3,0)', shape: [32, 32], orientation: 'ROW_MAJOR' },
            nd_shard_spec: {
                shard_shape: [32, 32],
                grid: '(0,0) – (3,0)',
                orientation: 'ROW_MAJOR',
                shard_distribution_strategy: 'ROUND_ROBIN_1D',
            },
        });
    });

    it('reads an interleaved DRAM config with no shard specs', () => {
        const config = parseMemoryConfigDevice(INTERLEAVED_DRAM);

        expect(config).toEqual({
            memory_layout: 'TensorMemoryLayout::INTERLEAVED',
            buffer_type: 'DRAM',
            shard_spec: 'std::nullopt',
        });
        expect(config).not.toHaveProperty('nd_shard_spec');
    });

    it('reads a config with a trailing per_core_allocation field the same', () => {
        const withField = `${HEIGHT_SHARDED_L1.slice(0, -1)},per_core_allocation=0)`;

        expect(parseMemoryConfigDevice(withField)).toEqual(parseMemoryConfigDevice(HEIGHT_SHARDED_L1));
    });

    it('joins each range of a multi-range grid as the printer writes it', () => {
        expect(parseMemoryConfigDevice(WIDTH_SHARDED_L1_TWO_RANGES)).toMatchObject({
            memory_layout: 'TensorMemoryLayout::WIDTH_SHARDED',
            shard_spec: { grid: '(0,0) – (7,6), (0,7) – (5,7)', shape: [32, 384], orientation: 'ROW_MAJOR' },
            nd_shard_spec: { grid: '(0,0) – (7,6), (0,7) – (5,7)', shard_shape: [32, 384] },
        });
    });

    it('also reads core ranges that close their own brace', () => {
        const wellFormed = HEIGHT_SHARDED_L1.replace('"y":0}], shape=', '"y":0}}], shape=');

        expect(parseMemoryConfigDevice(wellFormed)).toEqual(parseMemoryConfigDevice(HEIGHT_SHARDED_L1));
    });

    it("reads the shard spec's grid from shard_spec, not from nd_shard_spec", () => {
        const ndOnly = HEIGHT_SHARDED_L1.replace(
            /shard_spec=ShardSpec\{.*?\},nd_shard_spec=/,
            'shard_spec=std::nullopt,nd_shard_spec=',
        );
        const config = parseMemoryConfigDevice(ndOnly);

        expect(config?.shard_spec).toBe('std::nullopt');
        expect(config?.nd_shard_spec).toMatchObject({ grid: '(0,0) – (3,0)' });
    });

    it("reads an older capture's ShardSpec(...) and NdShardSpec(...) forms", () => {
        expect(parseMemoryConfigDevice(OLDER_HEIGHT_SHARDED_L1)).toEqual({
            memory_layout: 'TensorMemoryLayout::HEIGHT_SHARDED',
            buffer_type: 'L1',
            shard_spec: {
                grid: '(0,0) – (7,7)',
                shape: [1600, 96],
                orientation: 'ROW_MAJOR',
                halo: undefined,
                mode: 'PHYSICAL',
                physical_shard_shape: 'nullopt',
            },
            nd_shard_spec: {
                shard_shape: [1600, 96],
                grid: '(0,0) – (7,7)',
                orientation: 'ROW_MAJOR',
                shard_distribution_strategy: undefined,
            },
        });
    });

    it("reads an older NdShardSpec(...)'s distribution strategy when it prints one", () => {
        const withStrategy = OLDER_HEIGHT_SHARDED_L1.replace(
            'orientation=ShardOrientation::ROW_MAJOR),created',
            'orientation=ShardOrientation::ROW_MAJOR,shard_distribution_strategy=ShardDistributionStrategy::GRID_2D),created',
        );

        expect(parseMemoryConfigDevice(withStrategy)?.nd_shard_spec?.shard_distribution_strategy).toBe('GRID_2D');
    });

    it.each([
        ['grid heads', 'grid={['],
        ['grids missing their closing brace', 'grid={[(x=0,y=0) - (x=7,y=7)],'],
    ])('reads a long older NdShardSpec(...) of %s in linear time, with no nd_shard_spec', (_label, unit) => {
        const configOfSize = (size: number) =>
            `MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,buffer_type=BufferType::L1,shard_spec=std::nullopt,nd_shard_spec=NdShardSpec(${unit.repeat(Math.floor(size / unit.length))}))`;
        const config = parseMemoryConfigDevice(configOfSize(WORST_CASE_LENGTH));

        expect(config).toEqual({
            memory_layout: 'TensorMemoryLayout::HEIGHT_SHARDED',
            buffer_type: 'L1',
            shard_spec: 'std::nullopt',
        });
        expect(config).not.toHaveProperty('nd_shard_spec');
        expectReadsInLinearTime(parseMemoryConfigDevice, configOfSize);
    });

    it.each([
        [
            'a grid that is not a list of core ranges',
            '"grid":[{"start":{"x":0,"y":0},"end":{"x":3,"y":0}}]',
            '"grid":[{"start":0}]',
        ],
        ['a shard shape that is not a list of numbers', '"shard_shape":[32, 32]', '"shard_shape":"32x32"'],
    ])('leaves out an nd_shard_spec with %s', (_label, field, malformedField) => {
        const config = parseMemoryConfigDevice(HEIGHT_SHARDED_L1.replace(field, malformedField));

        expect(config).not.toBeNull();
        expect(config).not.toHaveProperty('nd_shard_spec');
    });

    it('keeps a grid it cannot read as written', () => {
        const config = parseMemoryConfigDevice(
            'MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,buffer_type=BufferType::L1,shard_spec=ShardSpec{grid=[{"start":0}], shape=[32, 32], orientation=ShardOrientation::ROW_MAJOR},nd_shard_spec=std::nullopt,created_with_nd_shard_spec=0)',
        );

        expect(config?.shard_spec).toMatchObject({ grid: '[{"start":0}]' });
    });

    it.each([
        ['an empty string', ''],
        ['a truncated config', HEIGHT_SHARDED_L1.slice(0, 120)],
        ['a config with an extra closer', `${INTERLEAVED_DRAM})`],
        ['a config without a buffer type', 'MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED)'],
        ['a tensor that holds a config', makeDeviceTensor(INTERLEAVED_DRAM)],
        ['garbage', 'not a memory config'],
    ])('returns null for %s', (_label, input) => {
        expect(parseMemoryConfigDevice(input)).toBeNull();
    });
});

describe('getBalancedSpan', () => {
    it('skips brackets inside quoted strings', () => {
        expect(getBalancedSpan('{"a":"}]"} tail', 0)).toBe('{"a":"}]"}');
    });

    it('returns null for a closer that matches no open bracket', () => {
        expect(getBalancedSpan('(a]', 0)).toBeNull();
    });

    it('lets a closer close the brackets left open above it, as the shard grid printer needs', () => {
        expect(getBalancedSpan('[{"a":{"b":1}] tail', 0)).toBe('[{"a":{"b":1}]');
    });
});
