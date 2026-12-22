// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import {
    getBufferFootprint,
    getL1BufferFootprints,
    getL1BufferSizes,
    getL1SmallPerCoreSize,
    normaliseL1BankCount,
} from '../src/functions/bufferFootprints';
import { L1_DEFAULT_BANK_COUNT } from '../src/definitions/L1MemorySize';
import { BufferAllocateNode, BufferData, BufferDeallocateNode, Node, NodeType } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';
import {
    FIXTURE_INTERLEAVED_L1_PARAMS,
    FIXTURE_L1_BANK_COUNT,
    buildBufferData,
    createNodeFactory,
} from './helpers/operationDetailsFixtures';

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

const getFootprints = (graph: Node[], snapshot: BufferData[] = [], l1BankCount = FIXTURE_L1_BANK_COUNT) =>
    getL1BufferFootprints(graph, snapshot, l1BankCount);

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

    it('keeps a sharded node on its own core count, whatever the bank count', () => {
        const { allocate } = createBuilders();
        const node = allocate({ num_cores: '8', size: '65536' });

        expect(getFootprints([node], [], 32).get(node.id)).toEqual({ perCoreSize: 8192, numCores: 8 });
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

    describe('interleaved nodes, which record no core count', () => {
        const INTERLEAVED = FIXTURE_INTERLEAVED_L1_PARAMS;

        it.each([
            [32, 65536, 2048],
            [FIXTURE_L1_BANK_COUNT, 1024 * FIXTURE_L1_BANK_COUNT, 1024],
        ])('splits one that records no size over %i banks, and marks it with them', (bankCount, size, perCoreSize) => {
            const { allocate } = createBuilders();
            const node = allocate({ num_cores: '0', size: String(size) });

            expect(getFootprints([node], [], bankCount).get(node.id)).toEqual({ perCoreSize, numCores: bankCount });
        });

        it('splits one over L1_DEFAULT_BANK_COUNT when given no bank count', () => {
            const { allocate } = createBuilders();
            const node = allocate({ num_cores: '0', size: String(SIZE * L1_DEFAULT_BANK_COUNT) });

            expect(getL1BufferFootprints([node], [], null).get(node.id)).toEqual({
                perCoreSize: SIZE,
                numCores: L1_DEFAULT_BANK_COUNT,
            });
        });

        it.each([0, -4, 1.5])(
            'splits one over L1_DEFAULT_BANK_COUNT for a bank count of %s, which no device gives',
            (bankCount) => {
                const { allocate } = createBuilders();
                const node = allocate({ num_cores: '0', size: String(SIZE * L1_DEFAULT_BANK_COUNT) });

                expect(getFootprints([node], [], bankCount).get(node.id)).toEqual({
                    perCoreSize: SIZE,
                    numCores: L1_DEFAULT_BANK_COUNT,
                });
            },
        );

        it('takes the size one records over its even split', () => {
            const { allocate } = createBuilders();
            const node = allocate({ ...INTERLEAVED, max_size_per_bank: String(RECORDED) });

            expect(getFootprints([node]).get(node.id)).toEqual({
                perCoreSize: RECORDED,
                numCores: FIXTURE_L1_BANK_COUNT,
            });
        });

        it('takes the size one with a blank core count records over 64 KiB split across 64 banks', () => {
            const { allocate } = createBuilders();
            const node = allocate({ num_cores: '', size: '65536', max_size_per_bank: '1536' });

            expect(getFootprints([node], [], L1_DEFAULT_BANK_COUNT).get(node.id)).toEqual({
                perCoreSize: 1536,
                numCores: L1_DEFAULT_BANK_COUNT,
            });
        });

        it("reads a recorded '0' on one as no figure", () => {
            const { allocate } = createBuilders();
            const node = allocate({ ...INTERLEAVED, max_size_per_bank: '0' });

            expect(getFootprints([node]).get(node.id)).toEqual({ perCoreSize: 1024, numCores: FIXTURE_L1_BANK_COUNT });
        });

        it("takes the snapshot's size for one the graph leaves live, still over the device's banks", () => {
            const { allocate } = createBuilders();
            const node = allocate(INTERLEAVED);

            expect(getFootprints([node], [snapshotRow({ max_size_per_bank: 2048 })]).get(node.id)).toEqual({
                perCoreSize: 2048,
                numCores: FIXTURE_L1_BANK_COUNT,
            });
        });

        it("takes the snapshot's size for the one left live at a reused address", () => {
            const { allocate, free } = createBuilders();

            expect(
                getPerCoreSizes([allocate(INTERLEAVED), free(INTERLEAVED), allocate(INTERLEAVED)], [snapshotRow()]),
            ).toEqual([1024, 1024, RECORDED]);
        });

        it("gives a free its allocation's size, so the totals balance", () => {
            const { allocate, free } = createBuilders();

            expect(
                getPerCoreSizes([allocate({ ...INTERLEAVED, max_size_per_bank: String(RECORDED) }), free(INTERLEAVED)]),
            ).toEqual([RECORDED, RECORDED]);
        });

        it('keeps the even split for a free without its allocation, though the snapshot records its address', () => {
            const { free } = createBuilders();
            const node = free(INTERLEAVED);

            expect(getFootprints([node], [snapshotRow()]).get(node.id)).toEqual({
                perCoreSize: 1024,
                numCores: FIXTURE_L1_BANK_COUNT,
            });
        });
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

describe('normaliseL1BankCount', () => {
    it('keeps a positive integer', () => {
        expect(normaliseL1BankCount(FIXTURE_L1_BANK_COUNT)).toBe(FIXTURE_L1_BANK_COUNT);
    });

    it.each([
        ['0', 0],
        ['a negative count', -4],
        ['a fraction', 1.5],
        ['NaN', NaN],
        ['a string', String(FIXTURE_L1_BANK_COUNT)],
        ['nothing', undefined],
    ])('reads %s as no bank count', (_label, value) => {
        expect(normaliseL1BankCount(value)).toBeNull();
    });
});

describe('getBufferFootprint', () => {
    it('splits an interleaved node the map lacks over L1_DEFAULT_BANK_COUNT', () => {
        const { allocate } = createBuilders();
        const node = allocate({ num_cores: '0', size: String(SIZE * L1_DEFAULT_BANK_COUNT) });

        expect(getBufferFootprint(node, new Map())).toEqual({
            perCoreSize: SIZE,
            numCores: L1_DEFAULT_BANK_COUNT,
        });
    });

    it('takes the even split for a node the map lacks, whatever it records', () => {
        const { allocate } = createBuilders();

        expect(getBufferFootprint(allocate({ max_size_per_bank: String(RECORDED) }), new Map())).toEqual({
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

describe('getL1BufferSizes l1SmallSizeByAddress', () => {
    // An L1 Small row of 12 B, which its live node records padded to 16 B.
    const UNPADDED = 12;
    const PADDED = 16;

    const l1SmallRow = (overrides: Partial<BufferData> = {}) =>
        snapshotRow({ buffer_type: BufferType.L1_SMALL, max_size_per_bank: UNPADDED, ...overrides });

    const getL1SmallSizes = (graph: Node[], snapshot: BufferData[]) =>
        getL1BufferSizes(graph, snapshot, FIXTURE_L1_BANK_COUNT).l1SmallSizeByAddress;

    it.each([
        ['a string', String(PADDED)],
        ['a number', PADDED],
    ])('takes the size a live node records as %s', (_label, maxSizePerBank) => {
        const { allocate } = createBuilders();

        expect(getL1SmallSizes([allocate({ max_size_per_bank: maxSizePerBank })], [l1SmallRow()])).toEqual(
            new Map([[ADDRESS, PADDED]]),
        );
    });

    it.each([
        ['records 0', { max_size_per_bank: '0' }],
        ['records nothing', {}],
    ])('aligns the snapshot size where the node %s', (_label, params) => {
        const { allocate } = createBuilders();

        expect(getL1SmallSizes([allocate(params)], [l1SmallRow()])).toEqual(new Map([[ADDRESS, PADDED]]));
    });

    it('aligns the snapshot size of a buffer the graph has no node for', () => {
        expect(getL1SmallSizes([], [l1SmallRow()])).toEqual(new Map([[ADDRESS, PADDED]]));
    });

    it('ignores what a freed allocation recorded', () => {
        const { allocate, free } = createBuilders();

        expect(getL1SmallSizes([allocate({ max_size_per_bank: '64' }), free()], [l1SmallRow()])).toEqual(
            new Map([[ADDRESS, PADDED]]),
        );
    });

    it('takes the live allocation at an address the operation frees and allocates again', () => {
        const { allocate, free } = createBuilders();
        // The freed allocation is the larger, so "the largest ever allocated" can't pass for "the live one".
        const graph = [allocate({ max_size_per_bank: '64' }), free(), allocate({ max_size_per_bank: String(PADDED) })];

        expect(getL1SmallSizes(graph, [l1SmallRow()])).toEqual(new Map([[ADDRESS, PADDED]]));
    });

    it('leaves out L1 and DRAM rows', () => {
        const { allocate } = createBuilders();
        const snapshot = [snapshotRow({ buffer_type: BufferType.L1 }), snapshotRow({ buffer_type: BufferType.DRAM })];

        expect(getL1SmallSizes([allocate({ max_size_per_bank: String(PADDED) })], snapshot)).toEqual(new Map());
    });

    it('does not take a DRAM node at the same address as an L1 Small row', () => {
        const { allocate } = createBuilders();
        const graph = [allocate({ type: 'DRAM', max_size_per_bank: '64' })];

        expect(getL1SmallSizes(graph, [l1SmallRow()])).toEqual(new Map([[ADDRESS, PADDED]]));
    });

    // Both orders, so neither "the last device wins" nor "the first device wins" passes.
    it.each([
        ['first', ['64', String(PADDED)]],
        ['last', [String(PADDED), '64']],
    ])('takes the largest across devices when the largest comes %s', (_label, sizes) => {
        const { allocate } = createBuilders();
        const graph = sizes.map((size, deviceId) => allocate({ device_id: String(deviceId), max_size_per_bank: size }));
        const snapshot = [l1SmallRow({ device_id: 0 }), l1SmallRow({ device_id: 1 })];

        expect(getL1SmallSizes(graph, snapshot)).toEqual(new Map([[ADDRESS, 64]]));
    });

    it('resolves each device against its own node before taking the largest', () => {
        const { allocate } = createBuilders();
        // Device 0's node records 16 B; device 1 has no node, and its snapshot row is the larger.
        const graph = [allocate({ device_id: '0', max_size_per_bank: String(PADDED) })];
        const snapshot = [l1SmallRow({ device_id: 0 }), l1SmallRow({ device_id: 1, max_size_per_bank: 32 })];

        expect(getL1SmallSizes(graph, snapshot)).toEqual(new Map([[ADDRESS, 32]]));
    });

    // Both orders, so neither "the last device wins" nor "the first device wins" passes.
    it.each([
        ['first', ['0', '1']],
        ['last', ['1', '0']],
    ])(
        "takes a device's own snapshot size where its node records 0, when the recording device comes %s",
        (_label, deviceIds) => {
            const { allocate } = createBuilders();
            const [recordingDevice, silentDevice] = deviceIds;
            const graph = deviceIds.map((deviceId) =>
                allocate({
                    device_id: deviceId,
                    max_size_per_bank: deviceId === recordingDevice ? String(PADDED) : '0',
                }),
            );
            const snapshot = [
                l1SmallRow({ device_id: Number(recordingDevice) }),
                l1SmallRow({ device_id: Number(silentDevice), max_size_per_bank: 32 }),
            ];

            expect(getL1SmallSizes(graph, snapshot)).toEqual(new Map([[ADDRESS, 32]]));
        },
    );

    it('matches a node that records no device id to a one-device snapshot', () => {
        const { allocate } = createBuilders();

        expect(getL1SmallSizes([allocate({ device_id: undefined, max_size_per_bank: '32' })], [l1SmallRow()])).toEqual(
            new Map([[ADDRESS, 32]]),
        );
    });
});

describe('getL1SmallPerCoreSize', () => {
    it.each([
        [0, 0],
        [4, 16],
        [12, 16],
        [16, 16],
        [17, 32],
        [516, 528],
    ])('rounds a snapshot size of %i bytes up to the L1 alignment, %i', (snapshotSize, expected) => {
        expect(getL1SmallPerCoreSize(snapshotSize, null)).toEqual(expected);
    });

    it.each([
        ['an aligned size', 48, 48],
        // Some older captures record the node's size unaligned, as the snapshot does.
        ['an unaligned size', 44, 48],
        // Its aligned snapshot would be 48: the node's figure wins, not the larger of the two.
        ['a size below the snapshot', 8, 16],
    ])('takes the size the node records over the snapshot, aligning %s', (_label, recordedSize, expected) => {
        expect(getL1SmallPerCoreSize(40, recordedSize)).toEqual(expected);
    });
});
