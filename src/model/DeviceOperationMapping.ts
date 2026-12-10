// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { PerfTableRow } from './PerfTable';

/**
 * One device operation from the memory report, optionally paired with the
 * performance-report row it was matched to.
 */
export interface DeviceOperationMapping {
    name: string;
    id: number;
    operationName: string;
    /**
     * The `function_start` node of the device operation's scope in the operation's captured graph,
     * or `null` when that node has no usable id.
     */
    startNodeId: number | null;
    perfData?: PerfTableRow;
}

/** One row of the op<->perf mapping. An op with no matched perf row has no `perfId`. */
export interface OpPerfLink {
    opId: number;
    perfId?: string;
}

export interface DeviceOperationOrderCandidates {
    functionStartOperations: DeviceOperationMapping[];
    functionEndOperations: DeviceOperationMapping[];
}
