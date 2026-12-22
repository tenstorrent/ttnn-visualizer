// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import {
    getBufferFootprint,
    getL1BufferFootprints,
    getL1BufferSizes,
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

describe('getL1BufferSizes liveRecordedSizeByAddress', () => {
    const getLiveRecordedSizes = (graph: Node[], snapshot: BufferData[] = []) =>
        getL1BufferSizes(graph, snapshot, FIXTURE_L1_BANK_COUNT).liveRecordedSizeByAddress;

    it.each([
        ['a string', String(RECORDED)],
        ['a number', RECORDED],
    ])('gives a live allocation the size its node records as %s', (_label, maxSizePerBank) => {
        const { allocate } = createBuilders();

        expect(getLiveRecordedSizes([allocate({ max_size_per_bank: maxSizePerBank })])).toEqual(
            new Map([[ADDRESS, RECORDED]]),
        );
    });

    it.each([
        ['records 0', { max_size_per_bank: '0' }],
        ['records nothing', {}],
    ])('leaves out an allocation whose node %s', (_label, params) => {
        const { allocate } = createBuilders();

        expect(getLiveRecordedSizes([allocate(params)], [snapshotRow()])).toEqual(new Map());
    });

    it('leaves out an allocation the operation frees', () => {
        const { allocate, free } = createBuilders();

        expect(getLiveRecordedSizes([allocate({ max_size_per_bank: String(RECORDED) }), free()])).toEqual(new Map());
    });

    it('leaves out a DRAM allocation, which shares no address space with L1', () => {
        const { allocate } = createBuilders();

        expect(getLiveRecordedSizes([allocate({ type: 'DRAM', max_size_per_bank: String(RECORDED) })])).toEqual(
            new Map(),
        );
    });

    it('takes the last allocation at an address the operation frees and allocates again', () => {
        const { allocate, free } = createBuilders();
        const graph = [
            allocate({ max_size_per_bank: '4096' }),
            free(),
            allocate({ max_size_per_bank: String(RECORDED) }),
        ];

        expect(getLiveRecordedSizes(graph)).toEqual(new Map([[ADDRESS, RECORDED]]));
    });

    // Both orders, so neither "the last device wins" nor "the first device wins" passes.
    it.each([
        ['first', ['4096', String(RECORDED)]],
        ['last', [String(RECORDED), '4096']],
    ])('takes the largest an address records across devices when the largest comes %s', (_label, sizes) => {
        const { allocate } = createBuilders();
        const graph = sizes.map((size, deviceId) => allocate({ device_id: String(deviceId), max_size_per_bank: size }));

        expect(getLiveRecordedSizes(graph)).toEqual(new Map([[ADDRESS, 4096]]));
    });

    // Both orders, so neither "the last device wins" nor "the first device wins" passes.
    it.each([
        ['first', ['0', '1']],
        ['last', ['1', '0']],
    ])(
        "takes a device's snapshot size where its own node records none, when the recording device comes %s",
        (_label, deviceIds) => {
            const { allocate } = createBuilders();
            const [recordingDevice, silentDevice] = deviceIds;
            const graph = deviceIds.map((deviceId) =>
                allocate({
                    device_id: deviceId,
                    max_size_per_bank: deviceId === recordingDevice ? String(RECORDED) : '0',
                }),
            );
            const snapshot = [
                snapshotRow({ device_id: Number(recordingDevice), max_size_per_bank: RECORDED - 4 }),
                snapshotRow({ device_id: Number(silentDevice), max_size_per_bank: RECORDED * 2 }),
            ];

            expect(getLiveRecordedSizes(graph, snapshot)).toEqual(new Map([[ADDRESS, RECORDED * 2]]));
        },
    );

    it('takes the snapshot size of a device whose allocation at the address predates the operation', () => {
        const { allocate } = createBuilders();
        const graph = [allocate({ device_id: '0', max_size_per_bank: String(RECORDED) })];
        const snapshot = [
            snapshotRow({ device_id: 0, max_size_per_bank: RECORDED - 4 }),
            snapshotRow({ device_id: 1, max_size_per_bank: RECORDED * 2 }),
        ];

        expect(getLiveRecordedSizes(graph, snapshot)).toEqual(new Map([[ADDRESS, RECORDED * 2]]));
    });

    it("keeps the recording device's size over its own smaller snapshot when no other device holds the address", () => {
        const { allocate } = createBuilders();
        const graph = [allocate({ device_id: '0', max_size_per_bank: String(RECORDED) })];
        const snapshot = [
            snapshotRow({ device_id: 0, max_size_per_bank: RECORDED * 2 }),
            snapshotRow({ device_id: 1, address: ADDRESS + 1, max_size_per_bank: RECORDED * 4 }),
        ];

        expect(getLiveRecordedSizes(graph, snapshot)).toEqual(new Map([[ADDRESS, RECORDED]]));
    });

    it.each([
        ['a one-device snapshot', [snapshotRow()]],
        ['no snapshot', []],
    ])('keys a node that records no device id by its address, with %s', (_label, snapshot) => {
        const { allocate } = createBuilders();
        const graph = [allocate({ device_id: undefined, max_size_per_bank: String(RECORDED) })];

        expect(getLiveRecordedSizes(graph, snapshot)).toEqual(new Map([[ADDRESS, RECORDED]]));
    });

    it('gives the snapshot size to the footprint of a live allocation that records none, and not to the map', () => {
        const { allocate } = createBuilders();
        const node = allocate({ max_size_per_bank: '0' });
        const { footprintByNodeId, liveRecordedSizeByAddress } = getL1BufferSizes(
            [node],
            [snapshotRow()],
            FIXTURE_L1_BANK_COUNT,
        );

        expect(footprintByNodeId.get(node.id)?.perCoreSize).toEqual(RECORDED);
        expect(liveRecordedSizeByAddress).toEqual(new Map());
    });
});
