// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AllocationFailureKind } from '../../src/definitions/AllocationFailure';
import { DramFallbackSignal } from '../../src/definitions/DramFallback';
import assertNever from '../../src/functions/assertNever';
import { getAllocationFailureDetail } from '../../src/functions/parseAllocationFailure';
import {
    AllocationFailureDetail,
    AllocationFailureResponseEntry,
    BankAllocationFailure,
    CircularBuffersBeyondL1Failure,
    CircularBuffersClashFailure,
} from '../../src/model/AllocationFailure';
import { BufferType } from '../../src/model/BufferType';
import { DramFallback, DramFallbackResponseEntry } from '../../src/model/DramFallback';
import { Operation } from '../../src/model/APIData';

const getCoreRangeResponseFields = ({
    coreRange,
    coreRangeFullLength,
}: CircularBuffersBeyondL1Failure | CircularBuffersClashFailure) =>
    coreRangeFullLength === undefined
        ? { core_range: coreRange }
        : { core_range: coreRange, core_range_full_length: coreRangeFullLength };

/**
 * What `GET /api/allocation-failures` sends for an app-shaped detail: the inverse of
 * `toAllocationFailureDetail`, as `_camel_keys` in `test_agent_failure_parity.py` reverses it.
 */
export const toAllocationFailureResponse = ({
    failure,
    failedDeviceOperations,
}: AllocationFailureDetail): AllocationFailureResponseEntry => {
    const operation = {
        operation_id: failure.operationId,
        operation_name: failure.operationName,
        failed_device_operations: failedDeviceOperations,
    };

    if (failure.kind === AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT) {
        return {
            ...operation,
            failure: {
                kind: failure.kind,
                address_limit: failure.addressLimit,
                allocated_address: failure.allocatedAddress,
            },
        };
    }

    if (failure.kind === AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1) {
        return {
            ...operation,
            failure: {
                kind: failure.kind,
                ...getCoreRangeResponseFields(failure),
                circular_buffer_region_end: failure.circularBufferRegionEnd,
                max_l1_bytes: failure.maxL1Bytes,
            },
        };
    }

    if (failure.kind === AllocationFailureKind.CIRCULAR_BUFFERS_CLASH) {
        return {
            ...operation,
            failure: {
                kind: failure.kind,
                ...getCoreRangeResponseFields(failure),
                circular_buffer_region_end: failure.circularBufferRegionEnd,
                l1_buffer_address: failure.l1BufferAddress,
            },
        };
    }

    const bank: BankAllocationFailure = failure;

    return {
        ...operation,
        failure: {
            kind: bank.kind,
            buffer_type: bank.bufferType,
            requested_bytes: bank.requestedBytes,
            num_banks: bank.numBanks,
            bytes_per_bank: bank.bytesPerBank,
            bank_size_bytes: bank.bankSizeBytes,
            allocated_bytes: bank.allocatedBytes,
            free_bytes: bank.freeBytes,
            largest_free_block_bytes: bank.largestFreeBlockBytes,
            placeable_bytes: bank.placeableBytes,
            largest_placeable_bytes: bank.largestPlaceableBytes,
        },
    };
};

/** What `GET /api/dram-fallbacks` sends for an app-shaped fallback: the inverse of `toDramFallback`. */
export const toDramFallbackResponse = (fallback: DramFallback): DramFallbackResponseEntry => {
    const outputs = {
        operation_id: fallback.operationId,
        dram_output_count: fallback.dramOutputCount,
        output_count: fallback.outputCount,
    };

    switch (fallback.signal) {
        case DramFallbackSignal.ARGUMENT_MISMATCH:
            return {
                ...outputs,
                signal: fallback.signal,
                requested_buffer_type: BufferType[fallback.requestedBufferType] as keyof typeof BufferType,
            };
        case DramFallbackSignal.RETRY_AFTER_FAILURE:
            return {
                ...outputs,
                signal: fallback.signal,
                failed_operation_id: fallback.failedOperationId,
                failed_operation_name: fallback.failedOperationName,
            };
        case DramFallbackSignal.IMPLICIT_REQUEST:
            return { ...outputs, signal: fallback.signal };
        default:
            return assertNever(fallback);
    }
};

/**
 * The `GET /api/allocation-failures` body for whole-list operation fixtures, derived with the app's
 * own `getAllocationFailureDetail`, which the agent failure parity golden holds the server's port to.
 */
export const toAllocationFailuresBody = (
    operations: Pick<Operation, 'id' | 'name' | 'error' | 'device_operations'>[],
): AllocationFailureResponseEntry[] =>
    operations
        .map(getAllocationFailureDetail)
        .filter((detail): detail is AllocationFailureDetail => detail !== null)
        .map(toAllocationFailureResponse);
