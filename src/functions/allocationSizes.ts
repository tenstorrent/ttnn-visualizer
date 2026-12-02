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
import { Allocation, AllocationSizeBucket, AllocationSizeHistogram } from '../model/AllocationSizes';
import { Buffer, BuffersByOperation, NodeType, Operation } from '../model/APIData';
import { TensorsByOperationByAddress } from '../model/BufferSummary';

export interface BufferAllocationSource {
    kind: BufferAllocationKind;
    /** One buffer per address per operation, as `getUniqueBuffersByOperation` leaves them. */
    uniqueBuffersByOperation: readonly BuffersByOperation[];
    tensorsByOperationByAddress: TensorsByOperationByAddress;
}

const NO_BUFFERS: readonly Buffer[] = [];

const isAllocatableSize = (size: number): boolean => Number.isFinite(size) && size >= 1;

/**
 * Snapshots show which buffers are live after each operation, so a buffer seen at consecutive
 * operations is one allocation and a gap starts another. Operations that recorded no buffer of any
 * kind are skipped: they say nothing about which buffers left.
 */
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

    sources.forEach(({ kind, uniqueBuffersByOperation, tensorsByOperationByAddress }) => {
        const buffersByOperationId = new Map<number, readonly Buffer[]>(
            uniqueBuffersByOperation.map(({ id, buffers }) => [id, buffers]),
        );
        let liveByKey = new Map<string, Allocation>();

        orderedOperationIds.forEach((operationId) => {
            const nextLiveByKey = new Map<string, Allocation>();

            (buffersByOperationId.get(operationId) ?? NO_BUFFERS).forEach(({ address, size }) => {
                if (!isAllocatableSize(size)) {
                    return;
                }

                const key = `${address}:${size}`;
                const live = liveByKey.get(key);

                if (live) {
                    live.lastOperationId = operationId;
                    nextLiveByKey.set(key, live);
                    return;
                }

                const allocation: Allocation = {
                    kind,
                    address,
                    size,
                    firstOperationId: operationId,
                    lastOperationId: operationId,
                    tensorId: tensorsByOperationByAddress.get(operationId)?.get(address)?.id ?? null,
                };

                allocations.push(allocation);
                nextLiveByKey.set(key, allocation);
            });

            liveByKey = nextLiveByKey;
        });
    });

    return allocations;
};

/** A `globally_allocated` CB is a view onto an L1 tensor already counted as a buffer, not an allocation. #1651 */
export const getCircularBufferAllocations = (
    operations: readonly Pick<Operation, 'id' | 'device_operations'>[],
): Allocation[] => {
    const allocations: Allocation[] = [];

    operations.forEach(({ id, device_operations: nodes }) => {
        nodes?.forEach((node) => {
            if (node.node_type !== NodeType.circular_buffer_allocate || !node.params) {
                return;
            }

            const { address: rawAddress, size: rawSize, globally_allocated: globallyAllocated } = node.params;
            const address = rawAddress === null || rawAddress === undefined ? Number.NaN : Number(rawAddress);
            const size = Number(rawSize);

            if (Number(globallyAllocated) === 1 || !Number.isFinite(address) || !isAllocatableSize(size)) {
                return;
            }

            allocations.push({
                kind: AllocationKind.CIRCULAR_BUFFER,
                address,
                size,
                firstOperationId: id,
                lastOperationId: id,
                tensorId: null,
            });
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

/**
 * The earliest few of each kind, those holding a tensor first: a hover listing "Buffer" three
 * times says less than one naming a tensor. Input order is chronological within each kind.
 */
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

export const buildAllocationSizeHistogram = (allocations: readonly Allocation[]): AllocationSizeHistogram => {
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

    const allocationsByBucket = Array.from({ length: maxExponent - minExponent + 1 }, (): Allocation[] => []);

    allocations.forEach((allocation, index) => {
        allocationsByBucket[exponents[index] - minExponent].push(allocation);
    });

    const buckets: AllocationSizeBucket[] = allocationsByBucket.map((bucketAllocations, offset) => ({
        exponent: minExponent + offset,
        minBytes: 2 ** (minExponent + offset),
        maxBytes: 2 ** (minExponent + offset + 1),
        allocations: bucketAllocations,
        countByKind: recordOfKinds((kind) => bucketAllocations.filter((allocation) => allocation.kind === kind).length),
        samplesByKind: getSamples(bucketAllocations),
    }));
    const presentKinds = new Set(allocations.map((allocation) => allocation.kind));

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
    operationNamesById: ReadonlyMap<number, string>,
): string => {
    const subject =
        allocation.tensorId !== null ? `Tensor ${allocation.tensorId}` : SAMPLE_SUBJECT_BY_KIND[allocation.kind];
    const operationName = operationNamesById.get(allocation.firstOperationId);
    const operation =
        operationName !== undefined ? `${allocation.firstOperationId} ${operationName}` : allocation.firstOperationId;

    return `${subject} · ${operation}`;
};
