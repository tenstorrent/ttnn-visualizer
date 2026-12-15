// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AllocationFailureKind, AllocationFailureReason } from '../definitions/AllocationFailure';
import { StringBufferType } from './BufferType';

interface AllocationFailureOperation {
    operationId: number;
    operationName: string;
}

/** A buffer that did not fit its banks. */
export interface BankAllocationFailure extends AllocationFailureOperation {
    kind: AllocationFailureKind.BANK_OUT_OF_MEMORY | AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES;
    /** `null` when tt-metal names a buffer type this app does not know. */
    bufferType: StringBufferType | null;
    requestedBytes: number;
    numBanks: number;
    bytesPerBank: number;
    bankSizeBytes: number;
    // Older tt-metal stops at the bank size, without the allocator statistics.
    allocatedBytes: number | null;
    freeBytes: number | null;
    largestFreeBlockBytes: number | null;
    // The dependency-aware check reports what is left of this allocator's free blocks large
    // enough for the request once other allocators' ranges are subtracted, so it is not free
    // space: a fragmented allocator has none. `null` for the plain check and for tt-metal
    // before the figures were added.
    placeableBytes: number | null;
    largestPlaceableBytes: number | null;
}

/**
 * An interleaved L1 buffer whose chosen free block lies below the interleaved region. tt-metal
 * reports only the two addresses: no size, bank count or buffer type.
 */
export interface InterleavedAddressLimitFailure extends AllocationFailureOperation {
    kind: AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT;
    /** Where the interleaved region starts; an interleaved L1 buffer may only lie at or above it. */
    addressLimit: number;
    /** Where the allocator placed the buffer, below the limit. */
    allocatedAddress: number;
}

/** A circular-buffer failure's core range. */
export interface CircularBufferCoreRange {
    coreRange: string;
    /** The core range's length when the server cut `coreRange`; absent when it is whole. */
    coreRangeFullLength?: number;
}

/** Static circular buffers that grow past the end of L1. */
export interface CircularBuffersBeyondL1Failure extends AllocationFailureOperation, CircularBufferCoreRange {
    kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1;
    circularBufferRegionEnd: number;
    maxL1Bytes: number;
}

/** Static circular buffers that run into an L1 buffer. */
export interface CircularBuffersClashFailure extends AllocationFailureOperation, CircularBufferCoreRange {
    kind: AllocationFailureKind.CIRCULAR_BUFFERS_CLASH;
    circularBufferRegionEnd: number;
    l1BufferAddress: number;
}

/** An allocation failure read out of an operation's recorded error. */
export type AllocationFailure =
    | BankAllocationFailure
    | InterleavedAddressLimitFailure
    | CircularBuffersBeyondL1Failure
    | CircularBuffersClashFailure;

/** Why an allocation did not fit, and the figures that show it. */
export interface AllocationFailureDiagnosis {
    reason: AllocationFailureReason;
    detail: string;
}

/** An operation's allocation failure, with where in its captured graph it failed. */
export interface AllocationFailureDetail {
    failure: AllocationFailure;
    /** Device operations whose launch did not complete; empty when the capture did not record one. */
    failedDeviceOperations: string[];
}

/** An allocation failure as the performance view lists it, joined to the linked perf report. */
export interface AllocationFailureListing extends AllocationFailureDetail {
    /** This operation's earlier device operations, which did run. Usually zero. */
    ranDeviceOperationCount: number;
    /**
     * Perf rows of those device operations: one each with devices merged, one per device
     * per operation with them unmerged (#2084).
     */
    linkedRowCount: number;
}

/** A bank failure as `GET /api/allocation-failures` serves it. */
export interface BankAllocationFailureResponse {
    kind: BankAllocationFailure['kind'];
    buffer_type: StringBufferType | null;
    requested_bytes: number;
    num_banks: number;
    bytes_per_bank: number;
    bank_size_bytes: number;
    allocated_bytes: number | null;
    free_bytes: number | null;
    largest_free_block_bytes: number | null;
    placeable_bytes: number | null;
    largest_placeable_bytes: number | null;
}

/** An interleaved L1 buffer below the interleaved address limit, as the route serves it. */
export interface InterleavedAddressLimitFailureResponse {
    kind: AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT;
    address_limit: number;
    allocated_address: number;
}

/** A circular-buffer failure's core range, as the route serves it. */
export interface CircularBufferCoreRangeResponse {
    core_range: string;
    /** The core range's length, sent only when the route cut it. */
    core_range_full_length?: number;
}

/** A circular-buffer failure past the end of L1, as the route serves it. */
export interface CircularBuffersBeyondL1FailureResponse extends CircularBufferCoreRangeResponse {
    kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1;
    circular_buffer_region_end: number;
    max_l1_bytes: number;
}

/** A circular-buffer clash with an L1 buffer, as the route serves it. */
export interface CircularBuffersClashFailureResponse extends CircularBufferCoreRangeResponse {
    kind: AllocationFailureKind.CIRCULAR_BUFFERS_CLASH;
    circular_buffer_region_end: number;
    l1_buffer_address: number;
}

/**
 * One operation's allocation failure from `GET /api/allocation-failures`: the agent's port of
 * `getAllocationFailureDetail`, run on the server so the performance view needs no captured graph. #2460
 */
export interface AllocationFailureResponseEntry {
    operation_id: number;
    operation_name: string;
    failure:
        | BankAllocationFailureResponse
        | InterleavedAddressLimitFailureResponse
        | CircularBuffersBeyondL1FailureResponse
        | CircularBuffersClashFailureResponse;
    failed_device_operations: string[];
}
