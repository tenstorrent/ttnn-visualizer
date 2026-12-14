// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { DramFallbackSignal } from '../definitions/DramFallback';
import { BufferType } from './BufferType';

export interface DramFallbackOutputs {
    operationId: number;
    dramOutputCount: number;
    outputCount: number;
}

/** The op asked for L1 in its memory config arguments, yet an output it allocated is in DRAM. */
export interface ArgumentMismatchFallback extends DramFallbackOutputs {
    signal: DramFallbackSignal.ARGUMENT_MISMATCH;
    requestedBufferType: BufferType;
}

/** A same-named op that ran just after one failed to allocate L1, with an output in DRAM. */
export interface RetryAfterFailureFallback extends DramFallbackOutputs {
    signal: DramFallbackSignal.RETRY_AFTER_FAILURE;
    failedOperationId: number;
    failedOperationName: string;
}

/** An op whose default output follows its input was given no memory config and an L1 input, yet its output is in DRAM. */
export interface ImplicitRequestFallback extends DramFallbackOutputs {
    signal: DramFallbackSignal.IMPLICIT_REQUEST;
}

/** A likely L1-to-DRAM fallback, inferred from the memory report rather than recorded in it. */
export type DramFallback = ArgumentMismatchFallback | RetryAfterFailureFallback | ImplicitRequestFallback;

/**
 * A likely fallback from `GET /api/dram-fallbacks`: the agent's port of `getDramFallbacks`, run on
 * the server so the performance view needs no operation's tensors or arguments. #2460
 */
export type DramFallbackResponseEntry = {
    operation_id: number;
    dram_output_count: number;
    output_count: number;
} & (
    | { signal: DramFallbackSignal.ARGUMENT_MISMATCH; requested_buffer_type: keyof typeof BufferType }
    | { signal: DramFallbackSignal.RETRY_AFTER_FAILURE; failed_operation_id: number; failed_operation_name: string }
    | { signal: DramFallbackSignal.IMPLICIT_REQUEST }
);
