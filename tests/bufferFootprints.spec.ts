// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getBufferFootprint, getL1BufferFootprints } from '../src/functions/bufferFootprints';
import { L1_NUM_CORES } from '../src/definitions/L1MemorySize';
import { BufferAllocateNode, BufferData, BufferDeallocateNode, Node, NodeType } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';
import { buildBufferData, createNodeFactory } from './helpers/operationDetailsFixtures';

// 4 KiB sharded over two cores splits evenly into 2 KiB a core, where a padded page records 3 KiB.
const SIZE = 4096;
const EVEN_SPLIT = 2048;
const RECORDED = 3072;
const ADDRESS = 100;

type Params = Record<string, unknown>;

const createBuilders = () => {
    const mkNode = createNodeFactory();
    // Every param a string, as the Wormhole captures write them.
    const bufferNode = (nodeType: NodeType, params: Params) =>
        mkNode({
            node_type: nodeType,
            params: {
                type: 'L1',
                size: String(SIZE),
                num_cores: '2',
                address: String(ADDRESS),
                device_id: '0',
                ...params,
            },
        } as unknown as Partial<Node>);

    return {
        allocate: (params: Params = {}) => bufferNode(NodeType.buffer_allocate, params) as BufferAllocateNode,
        free: (params: Params = {}) => bufferNode(NodeType.buffer_deallocate, params) as BufferDeallocateNode,
    };
};

const snapshotRow = (overrides: Partial<BufferData> = {}): BufferData =>
    buildBufferData({ address: ADDRESS, max_size_per_bank: RECORDED, ...overrides });

const getFootprints = (graph: Node[], snapshot: BufferData[] = []) => getL1BufferFootprints(graph, snapshot);

/** The per-core size each of the graph's nodes gets, in graph order. */
const getPerCoreSizes = (graph: Node[], snapshot: BufferData[] = []) => {
    const footprints = getFootprints(graph, snapshot);

    return graph.map((node) => footprints.get(node.id)?.perCoreSize);
};

describe('getL1BufferFootprints', () => {
    it.each([
        ['a string', String(RECORDED)],
        ['a number', RECORDED],
    ])('takes the max_size_per_bank a sharded node records as %s', (_label, recorded) => {
        const { allocate } = createBuilders();
        const node = allocate({ max_size_per_bank: recorded });

        expect(getFootprints([node]).get(node.id)).toEqual({ perCoreSize: RECORDED, numCores: 2 });
    });

    it.each([
        ['an L1', BufferType.L1],
        ['an L1 Small', BufferType.L1_SMALL],
    ])("takes %s snapshot row's size for the allocation the graph leaves live", (_label, bufferType) => {
        const { allocate } = createBuilders();

        expect(getPerCoreSizes([allocate()], [snapshotRow({ buffer_type: bufferType })])).toEqual([RECORDED]);
    });

    it("takes the size a live allocation records over the snapshot's", () => {
        const { allocate } = createBuilders();
        const node = allocate({ max_size_per_bank: String(RECORDED) });

        expect(getPerCoreSizes([node], [snapshotRow({ max_size_per_bank: RECORDED * 2 })])).toEqual([RECORDED]);
    });

    it('ignores a DRAM snapshot row at the same address', () => {
        const { allocate } = createBuilders();

        expect(getPerCoreSizes([allocate()], [snapshotRow({ buffer_type: BufferType.DRAM })])).toEqual([EVEN_SPLIT]);
    });

    it('takes the largest of snapshot rows at one device and address, as L1 pressure does', () => {
        const { allocate } = createBuilders();
        const snapshot = [snapshotRow({ max_size_per_bank: RECORDED * 2 }), snapshotRow()];

        expect(getPerCoreSizes([allocate()], snapshot)).toEqual([RECORDED * 2]);
    });

    it('keeps the even split for an allocation the graph frees, though the snapshot holds its address', () => {
        const { allocate, free } = createBuilders();

        expect(getPerCoreSizes([allocate(), free()], [snapshotRow()])).toEqual([EVEN_SPLIT, EVEN_SPLIT]);
    });

    it('resizes only the allocation left live at a reused address', () => {
        const { allocate, free } = createBuilders();

        expect(getPerCoreSizes([allocate(), free(), allocate()], [snapshotRow()])).toEqual([
            EVEN_SPLIT,
            EVEN_SPLIT,
            RECORDED,
        ]);
    });

    it('takes the later of two allocations at one address, with no free between, as the one left live', () => {
        const { allocate, free } = createBuilders();

        expect(getPerCoreSizes([allocate(), allocate()], [snapshotRow()])).toEqual([EVEN_SPLIT, RECORDED]);
        expect(getPerCoreSizes([allocate({ max_size_per_bank: String(RECORDED) }), allocate(), free()])).toEqual([
            RECORDED,
            EVEN_SPLIT,
            EVEN_SPLIT,
        ]);
    });

    it("gives a free that records no size its allocation's", () => {
        const { allocate, free } = createBuilders();

        expect(getPerCoreSizes([allocate({ max_size_per_bank: String(RECORDED) }), free()])).toEqual([
            RECORDED,
            RECORDED,
        ]);
    });

    it("gives a free its allocation's size over one it records itself, so the totals balance", () => {
        const { allocate, free } = createBuilders();

        expect(getPerCoreSizes([allocate(), free({ max_size_per_bank: String(RECORDED) })])).toEqual([
            EVEN_SPLIT,
            EVEN_SPLIT,
        ]);
    });

    it('keeps the size a free records when its allocation is not in the graph', () => {
        const { free } = createBuilders();

        expect(getPerCoreSizes([free({ max_size_per_bank: String(RECORDED) })])).toEqual([RECORDED]);
    });

    it('pairs no free with an allocation when neither carries an address', () => {
        const { allocate, free } = createBuilders();
        const graph = [
            allocate({ address: undefined, max_size_per_bank: String(RECORDED) }),
            free({ address: undefined }),
        ];

        expect(getPerCoreSizes(graph)).toEqual([RECORDED, EVEN_SPLIT]);
    });

    it("leaves an allocation live past a free without an address, so the snapshot's size stands", () => {
        const { allocate, free } = createBuilders();

        expect(getPerCoreSizes([allocate(), free({ address: undefined })], [snapshotRow()])).toEqual([
            RECORDED,
            EVEN_SPLIT,
        ]);
    });

    it('keeps the even split over L1_NUM_CORES for an interleaved node, which records no core count', () => {
        const { allocate } = createBuilders();
        const node = allocate({
            num_cores: '0',
            size: String(SIZE * L1_NUM_CORES),
            max_size_per_bank: String(RECORDED),
        });

        expect(getFootprints([node]).get(node.id)).toEqual({ perCoreSize: SIZE, numCores: L1_NUM_CORES });
    });

    it('keeps the even split over L1_NUM_CORES for a node that records no core count at all', () => {
        const { allocate } = createBuilders();
        const node = allocate({
            num_cores: undefined,
            size: String(SIZE * L1_NUM_CORES),
            max_size_per_bank: String(RECORDED),
        });

        expect(getFootprints([node]).get(node.id)).toEqual({ perCoreSize: SIZE, numCores: L1_NUM_CORES });
    });

    it('keeps the even split for an interleaved allocation left live, though the snapshot records its size', () => {
        const { allocate } = createBuilders();

        expect(
            getPerCoreSizes([allocate({ num_cores: '0', size: String(SIZE * L1_NUM_CORES) })], [snapshotRow()]),
        ).toEqual([SIZE]);
    });

    it.each([
        ["'0'", '0'],
        ['a blank', ''],
        ["'-1'", '-1'],
        ["'abc'", 'abc'],
    ])("reads %s on the node as no figure, so the snapshot's size stands", (_label, recorded) => {
        const { allocate } = createBuilders();

        expect(getPerCoreSizes([allocate({ max_size_per_bank: recorded })], [snapshotRow()])).toEqual([RECORDED]);
    });

    it('reads 0 in the snapshot as no figure, so the even split stands', () => {
        const { allocate } = createBuilders();

        expect(getPerCoreSizes([allocate()], [snapshotRow({ max_size_per_bank: 0 })])).toEqual([EVEN_SPLIT]);
    });

    describe('device keying', () => {
        it('matches a node without a device id to a snapshot of one device', () => {
            const { allocate } = createBuilders();

            expect(getPerCoreSizes([allocate({ device_id: undefined })], [snapshotRow()])).toEqual([RECORDED]);
        });

        it('matches it to neither device of a snapshot that holds two', () => {
            const { allocate } = createBuilders();
            const snapshot = [snapshotRow({ device_id: 0 }), snapshotRow({ device_id: 1 })];

            expect(getPerCoreSizes([allocate({ device_id: undefined })], snapshot)).toEqual([EVEN_SPLIT]);
        });

        it("gives each device's allocation at one address its own device's size", () => {
            const { allocate } = createBuilders();
            const snapshot = [
                snapshotRow({ device_id: 0 }),
                snapshotRow({ device_id: 1, max_size_per_bank: RECORDED * 2 }),
            ];

            expect(getPerCoreSizes([allocate({ device_id: '0' }), allocate({ device_id: '1' })], snapshot)).toEqual([
                RECORDED,
                RECORDED * 2,
            ]);
        });

        it('matches a string device id to a numeric one', () => {
            const { allocate } = createBuilders();

            expect(getPerCoreSizes([allocate({ device_id: '1' })], [snapshotRow({ device_id: 1 })])).toEqual([
                RECORDED,
            ]);
        });

        it('pairs a free with an allocation that gives no device id only when the snapshot holds one device', () => {
            const { allocate, free } = createBuilders();
            const graph = [
                allocate({ device_id: undefined, max_size_per_bank: String(RECORDED) }),
                free({ device_id: '0' }),
            ];

            expect(getPerCoreSizes(graph, [snapshotRow()])).toEqual([RECORDED, RECORDED]);
            expect(getPerCoreSizes(graph)).toEqual([RECORDED, EVEN_SPLIT]);
        });

        it("pairs no free on one device with another device's allocation at its address", () => {
            const { allocate, free } = createBuilders();
            const graph = [allocate({ device_id: '0', max_size_per_bank: String(RECORDED) }), free({ device_id: '1' })];

            expect(getPerCoreSizes(graph)).toEqual([RECORDED, EVEN_SPLIT]);
        });
    });
});

describe('getBufferFootprint', () => {
    it('takes the even split without the map, as callers that have none do', () => {
        const { allocate } = createBuilders();

        expect(getBufferFootprint(allocate({ max_size_per_bank: String(RECORDED) }))).toEqual({
            perCoreSize: EVEN_SPLIT,
            numCores: 2,
        });
    });

    it('takes the even split for a node the map does not hold, as DRAM buffers are not', () => {
        const { allocate } = createBuilders();
        const dram = allocate({ type: 'DRAM', num_cores: '0' });
        const footprints = getFootprints([dram]);

        expect(footprints.has(dram.id)).toBe(false);
        expect(getBufferFootprint(dram, footprints)).toEqual({ perCoreSize: SIZE, numCores: 1 });
    });
});
