// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import {
    ALLOCATION_KINDS,
    AllocationKind,
    BufferAllocationKind,
    SAMPLES_PER_BUCKET_SEGMENT,
    SMALL_ALLOCATION_THRESHOLD_BYTES,
} from '../definitions/AllocationSizes';
import { Allocation, AllocationSizeBucket, AllocationSizeHistogramData } from '../model/AllocationSizes';
import { Buffer, BuffersByOperation, NodeType, Operation, Tensor } from '../model/APIData';
import { BufferType } from '../model/BufferType';
import { isDeallocate } from '../definitions/Deallocate';
import { cbDeviceKey, createCbSlotKeys } from './cbDeviceSlots';
import { getGraphNodeAddress, isGloballyAllocatedCircularBuffer } from './graphNodeParams';

export interface BufferAllocationSource {
    kind: BufferAllocationKind;
    /** One buffer per address per operation, as `getUniqueBuffersByOperation` leaves them. */
    uniqueBuffersByOperation: readonly BuffersByOperation[];
    /** The tensor a buffer holds at the operation that allocated it, or null. */
    getTensorId: (operationId: number, address: number) => number | null;
}

const NO_BUFFERS: readonly Buffer[] = [];

const isAllocatableSize = (size: number): boolean => Number.isFinite(size) && size >= 1;

/** Older multi-device reports leave a mesh tensor's `address` null and record it only per device; the holder rule reads `address` alone. */
const isTensorAtAddress = (tensor: Pick<Tensor, 'address' | 'device_addresses'>, address: number): boolean =>
    tensor.address === address || (tensor.device_addresses?.includes(address) ?? false);

/** What `getAllocatedTensorId` reads of an operation, which a record carries as the full list did. */
export type AllocatingOperation = Pick<Operation, 'name' | 'inputs' | 'outputs'>;

/** The tensor the allocating operation itself places at the address on any device, matching the buffer type. */
export const getAllocatedTensorId = (
    operation: AllocatingOperation | undefined,
    address: number,
    bufferType: BufferType,
): number | null => {
    if (operation === undefined) {
        return null;
    }

    const freedInputs = isDeallocate(operation.name);
    let tensorId: number | null = null;

    // Inputs then outputs with the last match winning, the order `buildTensorsByOperationByAddress` takes holders in.
    [...(freedInputs ? [] : (operation.inputs ?? [])), ...(operation.outputs ?? [])].forEach((tensor) => {
        if (
            tensor &&
            isTensorAtAddress(tensor, address) &&
            (tensor.buffer_type === null || tensor.buffer_type === bufferType)
        ) {
            tensorId = tensor.id;
        }
    });

    return tensorId;
};

/** A buffer seen at consecutive recorded operations is one allocation; an operation that recorded nothing is skipped. */
export const getBufferAllocations = (sources: readonly BufferAllocationSource[]): Allocation[] => {
    const recordedOperationIds = new Set<number>();

    sources.forEach(({ uniqueBuffersByOperation }) =>
        uniqueBuffersByOperation.forEach(({ id, buffers }) => {
            if (buffers.length > 0) {
                recordedOperationIds.add(id);
            }
        }),
    );

    const orderedOperationIds = [...recordedOperationIds].sort((left, right) => left - right);
    const allocations: Allocation[] = [];

    sources.forEach(({ kind, uniqueBuffersByOperation, getTensorId }) => {
        const buffersByOperationId = new Map<number, readonly Buffer[]>(
            uniqueBuffersByOperation.map(({ id, buffers }) => [id, buffers]),
        );
        // Keyed by address alone: the device merge leaves one buffer per address per operation.
        let liveByAddress = new Map<number, Allocation>();

        orderedOperationIds.forEach((operationId) => {
            const nextLiveByAddress = new Map<number, Allocation>();

            (buffersByOperationId.get(operationId) ?? NO_BUFFERS).forEach(({ address, size }) => {
                if (!isAllocatableSize(size)) {
                    return;
                }

                const live = liveByAddress.get(address);

                if (live?.size === size) {
                    live.lastOperationId = operationId;
                    nextLiveByAddress.set(address, live);
                    return;
                }

                const allocation: Allocation = {
                    kind,
                    address,
                    size,
                    firstOperationId: operationId,
                    lastOperationId: operationId,
                    tensorId: getTensorId(operationId, address),
                };

                allocations.push(allocation);
                nextLiveByAddress.set(address, allocation);
            });

            liveByAddress = nextLiveByAddress;
        });
    });

    return allocations;
};

/** A circular buffer lives for the one operation that allocated it. */
export const toCircularBufferAllocation = (operationId: number, address: number, size: number): Allocation => ({
    kind: AllocationKind.CIRCULAR_BUFFER,
    address,
    size,
    firstOperationId: operationId,
    lastOperationId: operationId,
    tensorId: null,
});

/**
 * A mesh records one node per device for a CB; fold them as Operation details does, keeping same-device repeats. #1844
 *
 * Mirrored as `circular_buffer_allocations` in `backend/ttnn_visualizer/agent/circular_buffers.py`, which
 * `GET /api/circular-buffer-allocations` serves. No view calls this since #2460; it stays as the reference the
 * `circularBufferAllocationsParity` golden holds the port to.
 */
export const getCircularBufferAllocations = (
    operations: readonly Pick<Operation, 'id' | 'device_operations'>[],
): Allocation[] => {
    const allocations: Allocation[] = [];

    operations.forEach(({ id, device_operations: nodes }) => {
        const getSlotKey = createCbSlotKeys();
        const countedSlotKeys = new Set<string>();
        let deviceOperationNodeId: number | null = null;

        nodes?.forEach((node) => {
            if (node.node_type === NodeType.function_start) {
                deviceOperationNodeId = node.id;
                return;
            }

            if (node.node_type !== NodeType.circular_buffer_allocate || !node.params) {
                return;
            }

            const address = getGraphNodeAddress(node.params);
            const size = Number(node.params.size);

            if (isGloballyAllocatedCircularBuffer(node.params) || address === null || !isAllocatableSize(size)) {
                return;
            }

            const identity = `${deviceOperationNodeId}|${address}|${size}|${node.params.core_range_set}`;
            const slotKey = getSlotKey(identity, cbDeviceKey(node.params.device_id));

            if (countedSlotKeys.has(slotKey)) {
                return;
            }

            countedSlotKeys.add(slotKey);
            allocations.push(toCircularBufferAllocation(id, address, size));
        });
    });

    return allocations;
};

/** floor(log2(bytes)), corrected where floating point lands a hair either side of a power of two. */
export const getSizeBucketExponent = (bytes: number): number => {
    let exponent = Math.floor(Math.log2(bytes));

    if (2 ** exponent > bytes) {
        exponent -= 1;
    } else if (2 ** (exponent + 1) <= bytes) {
        exponent += 1;
    }

    return exponent;
};

export const isSmallAllocationBucket = (bucket: Pick<AllocationSizeBucket, 'maxBytes'>): boolean =>
    bucket.maxBytes <= SMALL_ALLOCATION_THRESHOLD_BYTES;

const recordOfKinds = <T>(makeValue: (kind: AllocationKind) => T): Record<AllocationKind, T> =>
    Object.fromEntries(ALLOCATION_KINDS.map((kind) => [kind, makeValue(kind)])) as Record<AllocationKind, T>;

/** The earliest few of each kind, those holding a tensor first, since a tensor says more in a hover. */
const getSamples = (allocations: readonly Allocation[]): Record<AllocationKind, Allocation[]> => {
    const withTensor = recordOfKinds<Allocation[]>(() => []);
    const withoutTensor = recordOfKinds<Allocation[]>(() => []);

    allocations.forEach((allocation) => {
        const samples = (allocation.tensorId !== null ? withTensor : withoutTensor)[allocation.kind];

        if (samples.length < SAMPLES_PER_BUCKET_SEGMENT) {
            samples.push(allocation);
        }
    });

    return recordOfKinds((kind) => [...withTensor[kind], ...withoutTensor[kind]].slice(0, SAMPLES_PER_BUCKET_SEGMENT));
};

export const buildAllocationSizeHistogram = (allocations: readonly Allocation[]): AllocationSizeHistogramData => {
    if (allocations.length === 0) {
        return { buckets: [], totalCount: 0, smallCount: 0, kinds: [] };
    }

    const exponents = allocations.map((allocation) => getSizeBucketExponent(allocation.size));
    let minExponent = Number.POSITIVE_INFINITY;
    let maxExponent = Number.NEGATIVE_INFINITY;

    // Not Math.min(...exponents): a large report spreads past the engine's argument limit.
    exponents.forEach((exponent) => {
        minExponent = Math.min(minExponent, exponent);
        maxExponent = Math.max(maxExponent, exponent);
    });

    const bucketCount = maxExponent - minExponent + 1;
    const allocationsByBucket = Array.from({ length: bucketCount }, (): Allocation[] => []);
    const countByKindByBucket = Array.from({ length: bucketCount }, () => recordOfKinds(() => 0));
    const presentKinds = new Set<AllocationKind>();

    allocations.forEach((allocation, index) => {
        const offset = exponents[index] - minExponent;

        allocationsByBucket[offset].push(allocation);
        countByKindByBucket[offset][allocation.kind] += 1;
        presentKinds.add(allocation.kind);
    });

    const buckets: AllocationSizeBucket[] = allocationsByBucket.map((bucketAllocations, offset) => ({
        exponent: minExponent + offset,
        minBytes: 2 ** (minExponent + offset),
        maxBytes: 2 ** (minExponent + offset + 1),
        allocations: bucketAllocations,
        countByKind: countByKindByBucket[offset],
        samplesByKind: getSamples(bucketAllocations),
    }));

    const smallCount = buckets
        .filter(isSmallAllocationBucket)
        .reduce((count, bucket) => count + bucket.allocations.length, 0);

    return {
        buckets,
        totalCount: allocations.length,
        smallCount,
        kinds: ALLOCATION_KINDS.filter((kind) => presentKinds.has(kind)),
    };
};

const SAMPLE_SUBJECT_BY_KIND: Readonly<Record<AllocationKind, string>> = {
    [AllocationKind.L1]: 'Buffer',
    [AllocationKind.L1_SMALL]: 'Buffer',
    [AllocationKind.CIRCULAR_BUFFER]: 'CB',
    [AllocationKind.DRAM]: 'Buffer',
};

/** "Tensor 12 · 40 ttnn.add": what the allocation held, then the operation that allocated it. */
export const getAllocationSampleLabel = (
    allocation: Allocation,
    operationLabelById: ReadonlyMap<number, string>,
): string => {
    const subject =
        allocation.tensorId !== null ? `Tensor ${allocation.tensorId}` : SAMPLE_SUBJECT_BY_KIND[allocation.kind];

    return `${subject} · ${operationLabelById.get(allocation.firstOperationId) ?? allocation.firstOperationId}`;
};
