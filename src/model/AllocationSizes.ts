// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AllocationKind } from '../definitions/AllocationSizes';

/** One allocation over the run: a buffer's run of consecutive snapshots, or one circular buffer allocation. */
export interface Allocation {
    kind: AllocationKind;
    address: number;
    /** Bytes per bank, as the buffer summary's Size column shows; per core for a circular buffer. */
    size: number;
    firstOperationId: number;
    lastOperationId: number;
    tensorId: number | null;
}

/** A circular buffer the histogram counts, as `GET /api/circular-buffer-allocations` sends it. #2460 */
export interface CircularBufferAllocationResponseEntry {
    operation_id: number;
    address: number;
    /** Per core. */
    size: number;
}

/** Sizes in [2^exponent, 2^(exponent + 1)). */
export interface AllocationSizeBucket {
    exponent: number;
    minBytes: number;
    maxBytes: number;
    allocations: Allocation[];
    countByKind: Record<AllocationKind, number>;
    /** A few of each kind for the hover, those holding a tensor first. */
    samplesByKind: Record<AllocationKind, Allocation[]>;
}

export interface AllocationSizeHistogramData {
    /** Contiguous from the smallest to the largest bucket, so a gap in the middle is drawn empty. */
    buckets: AllocationSizeBucket[];
    totalCount: number;
    smallCount: number;
    /** Kinds with at least one allocation, in stack order. */
    kinds: AllocationKind[];
}
