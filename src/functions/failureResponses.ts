// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AllocationFailureKind } from '../definitions/AllocationFailure';
import { DramFallbackSignal } from '../definitions/DramFallback';
import {
    AllocationFailure,
    AllocationFailureDetail,
    AllocationFailureResponseEntry,
    CircularBuffersBeyondL1FailureResponse,
    CircularBuffersClashFailureResponse,
} from '../model/AllocationFailure';
import { BufferType } from '../model/BufferType';
import { DramFallback, DramFallbackResponseEntry } from '../model/DramFallback';
import assertNever from './assertNever';

// The routes serve the agent's ports, whose answers are snake_case and name no operation in a
// failure. These restate them as the app's models, as `_camel_keys` and `_app_fallback` in
// `test_agent_failure_parity.py` do for the golden the app's own functions are held to. #2460

// `report_allocation_failures` cuts a crafted core range and sends its length beside it, which the summary then marks.
const getCoreRangeFields = ({
    core_range: coreRange,
    core_range_full_length: coreRangeFullLength,
}: CircularBuffersBeyondL1FailureResponse | CircularBuffersClashFailureResponse) =>
    coreRangeFullLength === undefined ? { coreRange } : { coreRange, coreRangeFullLength };

const toAllocationFailure = ({
    operation_id: operationId,
    operation_name: operationName,
    failure,
}: AllocationFailureResponseEntry): AllocationFailure => {
    if (failure.kind === AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT) {
        return {
            operationId,
            operationName,
            kind: failure.kind,
            addressLimit: failure.address_limit,
            allocatedAddress: failure.allocated_address,
        };
    }

    if (failure.kind === AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1) {
        return {
            operationId,
            operationName,
            kind: failure.kind,
            ...getCoreRangeFields(failure),
            circularBufferRegionEnd: failure.circular_buffer_region_end,
            maxL1Bytes: failure.max_l1_bytes,
        };
    }

    if (failure.kind === AllocationFailureKind.CIRCULAR_BUFFERS_CLASH) {
        return {
            operationId,
            operationName,
            kind: failure.kind,
            ...getCoreRangeFields(failure),
            circularBufferRegionEnd: failure.circular_buffer_region_end,
            l1BufferAddress: failure.l1_buffer_address,
        };
    }

    return {
        operationId,
        operationName,
        kind: failure.kind,
        bufferType: failure.buffer_type,
        requestedBytes: failure.requested_bytes,
        numBanks: failure.num_banks,
        bytesPerBank: failure.bytes_per_bank,
        bankSizeBytes: failure.bank_size_bytes,
        allocatedBytes: failure.allocated_bytes,
        freeBytes: failure.free_bytes,
        largestFreeBlockBytes: failure.largest_free_block_bytes,
        placeableBytes: failure.placeable_bytes,
        largestPlaceableBytes: failure.largest_placeable_bytes,
    };
};

export const toAllocationFailureDetail = (entry: AllocationFailureResponseEntry): AllocationFailureDetail => ({
    failure: toAllocationFailure(entry),
    failedDeviceOperations: entry.failed_device_operations,
});

export const toDramFallback = (entry: DramFallbackResponseEntry): DramFallback => {
    const outputs = {
        operationId: entry.operation_id,
        dramOutputCount: entry.dram_output_count,
        outputCount: entry.output_count,
    };

    switch (entry.signal) {
        case DramFallbackSignal.ARGUMENT_MISMATCH:
            return {
                ...outputs,
                signal: entry.signal,
                requestedBufferType: BufferType[entry.requested_buffer_type],
            };
        case DramFallbackSignal.RETRY_AFTER_FAILURE:
            return {
                ...outputs,
                signal: entry.signal,
                failedOperationId: entry.failed_operation_id,
                failedOperationName: entry.failed_operation_name,
            };
        case DramFallbackSignal.IMPLICIT_REQUEST:
            return { ...outputs, signal: entry.signal };
        default:
            return assertNever(entry);
    }
};
