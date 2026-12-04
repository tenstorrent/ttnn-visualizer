// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { ALLOCATION_KINDS, AllocationKind, SAMPLES_PER_BUCKET_SEGMENT } from '../src/definitions/AllocationSizes';
import {
    BufferAllocationSource,
    buildAllocationSizeHistogram,
    getAllocatedTensorId,
    getAllocationSampleLabel,
    getBufferAllocations,
    getCircularBufferAllocations,
    getSizeBucketExponent,
} from '../src/functions/allocationSizes';
import { getUniqueBuffersByOperation } from '../src/functions/lateDeallocation';
import { BuffersByOperation, Node, NodeType, Operation, Tensor } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';
import { makeAllocation as allocation } from './helpers/allocationFixtures';

type BufferSpec = [address: number, size: number, deviceId?: number];

const buffersByOperation = (bufferType: BufferType, snapshots: Record<number, BufferSpec[]>): BuffersByOperation[] =>
    Object.entries(snapshots).map(([id, buffers]) => ({
        id: Number(id),
        name: `op${id}`,
        buffers: buffers.map(([address, size, deviceId = 0]) => ({
            address,
            size,
            buffer_type: bufferType,
            device_id: deviceId,
        })),
    }));

type TensorIdLookup = BufferAllocationSource['getTensorId'];

const NO_TENSOR: TensorIdLookup = () => null;

const source = (
    kind: BufferAllocationSource['kind'],
    bufferType: BufferType,
    snapshots: Record<number, BufferSpec[]>,
    getTensorId: TensorIdLookup = NO_TENSOR,
): BufferAllocationSource => ({
    kind,
    uniqueBuffersByOperation: getUniqueBuffersByOperation(buffersByOperation(bufferType, snapshots)),
    getTensorId,
});

const l1 = (snapshots: Record<number, BufferSpec[]>, getTensorId?: TensorIdLookup) =>
    source(AllocationKind.L1, BufferType.L1, snapshots, getTensorId);

const cbNode = (params: Record<string, unknown>): Node =>
    ({ node_type: NodeType.circular_buffer_allocate, params, id: 0, connections: [] }) as unknown as Node;

describe('getSizeBucketExponent', () => {
    it.each([
        [1, 0],
        [3, 1],
        [1023, 9],
        [1024, 10],
        [1025, 10],
        [2 ** 40 - 1, 39],
        [2 ** 40, 40],
    ])('puts %d bytes in bucket 2^%d', (bytes, exponent) => {
        expect(getSizeBucketExponent(bytes)).toBe(exponent);
    });
});

describe('getBufferAllocations', () => {
    it('counts a buffer live across consecutive operations once', () => {
        const allocations = getBufferAllocations([l1({ 1: [[1000, 2048]], 2: [[1000, 2048]], 3: [[1000, 2048]] })]);

        expect(allocations).toEqual([allocation({ firstOperationId: 1, lastOperationId: 3 })]);
    });

    it('starts a new allocation when a buffer leaves a snapshot and comes back', () => {
        const allocations = getBufferAllocations([l1({ 1: [[1000, 2048]], 2: [[5000, 64]], 3: [[1000, 2048]] })]);

        expect(allocations.filter(({ address }) => address === 1000)).toHaveLength(2);
    });

    it('starts a new allocation when the size at an address changes', () => {
        const allocations = getBufferAllocations([l1({ 1: [[1000, 2048]], 2: [[1000, 4096]] })]);

        expect(allocations.map(({ size }) => size)).toEqual([2048, 4096]);
    });

    it('skips an operation that recorded no buffers of any kind', () => {
        const allocations = getBufferAllocations([l1({ 1: [[1000, 2048]], 2: [], 3: [[1000, 2048]] })]);

        expect(allocations).toEqual([allocation({ firstOperationId: 1, lastOperationId: 3 })]);
    });

    it('ends an allocation at an operation that recorded only other kinds', () => {
        const allocations = getBufferAllocations([
            l1({ 1: [[1000, 2048]], 2: [], 3: [[1000, 2048]] }),
            source(AllocationKind.DRAM, BufferType.DRAM, { 1: [], 2: [[9000, 4096]], 3: [] }),
        ]);

        expect(allocations.filter(({ kind }) => kind === AllocationKind.L1)).toHaveLength(2);
    });

    it('counts a buffer every device holds once, as the plot merges devices', () => {
        const allocations = getBufferAllocations([
            l1({
                1: [
                    [1000, 2048, 0],
                    [1000, 2048, 1],
                ],
                2: [
                    [1000, 2048, 0],
                    [1000, 2048, 1],
                ],
            }),
        ]);

        expect(allocations).toHaveLength(1);
    });

    it('asks for the tensor only at the operation that first shows the buffer', () => {
        const lookups: [number, number][] = [];
        const getTensorId: TensorIdLookup = (operationId, address) => {
            lookups.push([operationId, address]);

            return operationId * 10;
        };

        const [first] = getBufferAllocations([l1({ 1: [[1000, 2048]], 2: [[1000, 2048]] }, getTensorId)]);

        expect(first.tensorId).toBe(10);
        expect(lookups).toEqual([[1, 1000]]);
    });

    it('orders operations numerically, so operation 10 follows operation 9', () => {
        const allocations = getBufferAllocations([
            l1({ 9: [[1000, 2048]], 10: [[1000, 2048]], 11: [[1000, 2048]], 100: [[1000, 2048]] }),
        ]);

        expect(allocations).toEqual([allocation({ firstOperationId: 9, lastOperationId: 100 })]);
    });

    it('drops a buffer with no size, which no log bucket can hold', () => {
        expect(getBufferAllocations([l1({ 1: [[1000, 0]] })])).toEqual([]);
    });
});

describe('getAllocatedTensorId', () => {
    const tensor = (id: number, address: number | null, bufferType: BufferType | null = BufferType.L1) =>
        ({ id, address, buffer_type: bufferType }) as Tensor;

    it("takes the operation's output over an input at the same address", () => {
        const operation = { name: 'ttnn.add', inputs: [tensor(1, 1000)], outputs: [tensor(2, 1000)] };

        expect(getAllocatedTensorId(operation, 1000, BufferType.L1)).toBe(2);
    });

    it('ignores a tensor of another buffer type at the same address', () => {
        const operation = { name: 'ttnn.add', inputs: [], outputs: [tensor(2, 1000, BufferType.DRAM)] };

        expect(getAllocatedTensorId(operation, 1000, BufferType.L1)).toBeNull();
        expect(getAllocatedTensorId(operation, 1000, BufferType.DRAM)).toBe(2);
    });

    it('ignores what a deallocate frees, and an operation it does not know', () => {
        const operation = { name: 'ttnn.deallocate', inputs: [tensor(1, 1000)], outputs: [] };

        expect(getAllocatedTensorId(operation, 1000, BufferType.L1)).toBeNull();
        expect(getAllocatedTensorId(undefined, 1000, BufferType.L1)).toBeNull();
    });

    it('takes a tensor whose buffer type the report left out', () => {
        const operation = { name: 'ttnn.add', inputs: [], outputs: [tensor(2, 1000, null)] };

        expect(getAllocatedTensorId(operation, 1000, BufferType.DRAM)).toBe(2);
    });

    it('takes an input when no output sits at the address', () => {
        const operation = { name: 'ttnn.add', inputs: [tensor(1, 1000)], outputs: [tensor(2, 2000)] };

        expect(getAllocatedTensorId(operation, 1000, BufferType.L1)).toBe(1);
    });

    it('finds a mesh tensor that an older report records only per device', () => {
        const operation = {
            name: 'ttnn.add',
            inputs: [],
            outputs: [{ ...tensor(2, null), device_addresses: [null, 1000] }],
        };

        expect(getAllocatedTensorId(operation, 1000, BufferType.L1)).toBe(2);
        expect(getAllocatedTensorId(operation, 2000, BufferType.L1)).toBeNull();
    });
});

describe('getCircularBufferAllocations', () => {
    const operation = (id: number, nodes: Node[]): Pick<Operation, 'id' | 'device_operations'> => ({
        id,
        device_operations: nodes,
    });
    const cb = (deviceId: number, coreRangeSet = '{[0-0 - 7-7]}') =>
        cbNode({ address: '100', size: '64', core_range_set: coreRangeSet, device_id: deviceId });
    const functionStart = (id: number) =>
        ({ node_type: NodeType.function_start, params: {}, id, connections: [] }) as unknown as Node;

    it('counts every allocation node, string or numeric', () => {
        const allocations = getCircularBufferAllocations([
            operation(4, [
                cbNode({ address: '99488', size: '32', globally_allocated: '0' }),
                cbNode({ address: 99488, size: 131072 }),
            ]),
        ]);

        expect(allocations).toEqual([
            allocation({
                kind: AllocationKind.CIRCULAR_BUFFER,
                address: 99488,
                size: 32,
                firstOperationId: 4,
                lastOperationId: 4,
            }),
            allocation({
                kind: AllocationKind.CIRCULAR_BUFFER,
                address: 99488,
                size: 131072,
                firstOperationId: 4,
                lastOperationId: 4,
            }),
        ]);
    });

    it('counts a CB once across the devices of a mesh, but a repeat on one device twice', () => {
        const allocations = getCircularBufferAllocations([
            operation(1, [functionStart(10), cb(0), cb(1), cb(0), cb(1), functionStart(20), cb(0), cb(1)]),
            operation(2, [functionStart(30), cb(0), cb(1)]),
        ]);

        expect(allocations.map(({ firstOperationId }) => firstOperationId)).toEqual([1, 1, 1, 2]);
    });

    // A repeat on one device counts twice whatever its identity, so only another device's copy tests the fold key.
    it('keeps CBs on different core ranges apart across devices, at one address and size', () => {
        const allocations = getCircularBufferAllocations([
            operation(1, [functionStart(10), cb(0), cb(1, '{[8-0 - 9-7]}')]),
        ]);

        expect(allocations).toHaveLength(2);
    });

    it('keeps CBs of different device operations apart across devices', () => {
        const allocations = getCircularBufferAllocations([
            operation(1, [functionStart(10), cb(0), functionStart(20), cb(1)]),
        ]);

        expect(allocations).toHaveLength(2);
    });

    it('counts a CB recorded before any device operation starts', () => {
        expect(getCircularBufferAllocations([operation(1, [cb(0), cb(1)])])).toHaveLength(1);
    });

    it.each([
        ['not a number', 'abc'],
        ['zero', '0'],
        ['missing', undefined],
    ])('skips a CB whose size is %s', (_case, size) => {
        expect(getCircularBufferAllocations([operation(1, [cbNode({ address: '100', size })])])).toEqual([]);
    });

    it('counts nothing for an operation without a captured graph', () => {
        expect(getCircularBufferAllocations([{ id: 1, device_operations: null as unknown as Node[] }])).toEqual([]);
    });

    it('skips a globally allocated CB, which is a view onto a tensor already counted', () => {
        const allocations = getCircularBufferAllocations([
            operation(1, [
                cbNode({ address: '100', size: '64', globally_allocated: '1' }),
                cbNode({ address: 100, size: 64, globally_allocated: 1 }),
            ]),
        ]);

        expect(allocations).toEqual([]);
    });

    it('skips a node without an address, and other node types', () => {
        const allocations = getCircularBufferAllocations([
            operation(1, [
                cbNode({ address: null, size: '64' }),
                { node_type: NodeType.buffer_allocate, params: { address: '1', size: '2' } } as unknown as Node,
            ]),
        ]);

        expect(allocations).toEqual([]);
    });
});

describe('buildAllocationSizeHistogram', () => {
    it('is empty for no allocations', () => {
        expect(buildAllocationSizeHistogram([])).toEqual({ buckets: [], totalCount: 0, smallCount: 0, kinds: [] });
    });

    it('draws every bucket between the smallest and the largest, empty ones included', () => {
        const histogram = buildAllocationSizeHistogram([allocation({ size: 16 }), allocation({ size: 2048 })]);

        expect(histogram.buckets.map(({ exponent }) => exponent)).toEqual([4, 5, 6, 7, 8, 9, 10, 11]);
        expect(histogram.buckets.map(({ allocations }) => allocations.length)).toEqual([1, 0, 0, 0, 0, 0, 0, 1]);
        expect(histogram.buckets[0]).toMatchObject({ minBytes: 16, maxBytes: 32 });
    });

    it('splits each bucket by kind and lists only the kinds present, in stack order', () => {
        const histogram = buildAllocationSizeHistogram([
            allocation({ kind: AllocationKind.DRAM, size: 1500 }),
            allocation({ kind: AllocationKind.L1, size: 1100 }),
            allocation({ kind: AllocationKind.L1, size: 1900 }),
        ]);

        expect(histogram.kinds).toEqual([AllocationKind.L1, AllocationKind.DRAM]);
        expect(histogram.buckets[0].countByKind).toEqual({
            [AllocationKind.L1]: 2,
            [AllocationKind.L1_SMALL]: 0,
            [AllocationKind.CIRCULAR_BUFFER]: 0,
            [AllocationKind.DRAM]: 1,
        });
    });

    it('samples the earliest few of each kind', () => {
        const allocations = Array.from({ length: SAMPLES_PER_BUCKET_SEGMENT + 2 }, (_, index) =>
            allocation({ firstOperationId: index, tensorId: index }),
        );

        const [bucket] = buildAllocationSizeHistogram(allocations).buckets;

        expect(bucket.samplesByKind[AllocationKind.L1].map(({ tensorId }) => tensorId)).toEqual(
            Array.from({ length: SAMPLES_PER_BUCKET_SEGMENT }, (_, index) => index),
        );
        expect(bucket.allocations).toHaveLength(SAMPLES_PER_BUCKET_SEGMENT + 2);
    });

    it('samples allocations holding a tensor before those that hold none', () => {
        const [bucket] = buildAllocationSizeHistogram([
            allocation({ firstOperationId: 1 }),
            allocation({ firstOperationId: 2 }),
            allocation({ firstOperationId: 3, tensorId: 30 }),
        ]).buckets;

        expect(bucket.samplesByKind[AllocationKind.L1].map(({ firstOperationId }) => firstOperationId)).toEqual([
            3, 1, 2,
        ]);
    });

    it('samples each kind from its own allocations in a mixed bucket', () => {
        const [bucket] = buildAllocationSizeHistogram([
            allocation({ kind: AllocationKind.DRAM, tensorId: 1 }),
            allocation({ kind: AllocationKind.L1, tensorId: 2 }),
            allocation({ kind: AllocationKind.DRAM, tensorId: 3 }),
            allocation({ kind: AllocationKind.L1 }),
        ]).buckets;

        expect(bucket.samplesByKind[AllocationKind.L1].map(({ tensorId }) => tensorId)).toEqual([2, null]);
        expect(bucket.samplesByKind[AllocationKind.DRAM].map(({ tensorId }) => tensorId)).toEqual([1, 3]);
        expect(bucket.samplesByKind[AllocationKind.CIRCULAR_BUFFER]).toEqual([]);
    });

    it('buckets 200,000 allocations from 1 B to 1 GiB, counting every one by kind', () => {
        const allocations = Array.from({ length: 200_000 }, (_, index) =>
            allocation({ size: 2 ** (index % 31), kind: ALLOCATION_KINDS[index % ALLOCATION_KINDS.length] }),
        );

        const histogram = buildAllocationSizeHistogram(allocations);
        const countedByKind = histogram.buckets.map(({ countByKind }) =>
            Object.values(countByKind).reduce((sum, count) => sum + count, 0),
        );

        expect(histogram.buckets).toHaveLength(31);
        expect(countedByKind).toEqual(histogram.buckets.map((bucket) => bucket.allocations.length));
        expect(countedByKind.reduce((sum, count) => sum + count, 0)).toBe(histogram.totalCount);
        expect(histogram.totalCount).toBe(200_000);
        expect(histogram.kinds).toEqual(ALLOCATION_KINDS);
    });

    it('counts allocations under 1 KiB as small, and 1 KiB itself as not', () => {
        const histogram = buildAllocationSizeHistogram([
            allocation({ size: 4 }),
            allocation({ size: 1023 }),
            allocation({ size: 1024 }),
        ]);

        expect(histogram.smallCount).toBe(2);
        expect(histogram.totalCount).toBe(3);
    });
});

describe('getAllocationSampleLabel', () => {
    const operationLabelById = new Map([[40, '40 ttnn.add']]);

    it('names the tensor and the operation that allocated it', () => {
        expect(getAllocationSampleLabel(allocation({ tensorId: 12, firstOperationId: 40 }), operationLabelById)).toBe(
            'Tensor 12 · 40 ttnn.add',
        );
    });

    it('says what it was when there is no tensor', () => {
        expect(
            getAllocationSampleLabel(
                allocation({ kind: AllocationKind.CIRCULAR_BUFFER, firstOperationId: 40 }),
                operationLabelById,
            ),
        ).toBe('CB · 40 ttnn.add');
        expect(getAllocationSampleLabel(allocation({ firstOperationId: 41 }), operationLabelById)).toBe('Buffer · 41');
    });
});
