// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { countDeviceOperations } from '../../src/components/operation-graph/opGraphDeviceSubgraph';
import { getDeviceOperationNames, getLinkableDeviceOperations } from '../../src/functions/linkableDeviceOperations';
import { processInputsOutputs } from '../../src/functions/processMemoryAllocations';
import { getCallSiteFrame } from '../../src/functions/stackTraceSource';
import { Node, OperationSummariesResponse, OperationSummary } from '../../src/model/APIData';

/** The fields of a whole-list operation fixture a summary is derived from. */
export interface SummarisableOperation {
    // Some fixtures build ids from mixed tuples; the server always sends a number
    id: number | string;
    name: string;
    stack_trace?: string | null;
    stack_trace_source_file_id?: number | null;
    device_operations?: object[];
    error?: object | null;
}

/**
 * The summary `GET /api/operation-summaries` sends for a whole-list operation fixture. Derived
 * with the app's own functions, which `operationSummariesParity.spec.ts` holds the server's port
 * to, so a spec can serve both endpoints from one fixture and they cannot disagree.
 */
export const toOperationSummary = (operation: SummarisableOperation): OperationSummary => {
    const nodes = (operation.device_operations ?? []) as Node[];
    const { starts, ends } = getLinkableDeviceOperations(nodes);
    const toAnswer = ({ name, startNodeId }: { name: string; startNodeId: number }) => ({
        name,
        start_node_id: startNodeId ?? null,
    });
    const callSite = getCallSiteFrame(operation.stack_trace ?? null);

    return {
        id: Number(operation.id),
        name: operation.name,
        rank: 0,
        call_site: callSite && { file: callSite.file, line: callSite.line, function: callSite.function },
        stack_trace_source_file_id: operation.stack_trace_source_file_id ?? null,
        device_operation_names: getDeviceOperationNames(nodes),
        graph_device_operation_count: countDeviceOperations({ processedConnections: processInputsOutputs(nodes) }),
        linkable_device_operations: { starts: starts.map(toAnswer), ends: ends.map(toAnswer) },
        has_error: !!operation.error,
    };
};

/** The single-page envelope the server answers with for these operations. */
export const toOperationSummariesResponse = (operations: SummarisableOperation[]): OperationSummariesResponse => ({
    operations: operations.map(toOperationSummary),
    next_cursor: null,
    has_more: false,
    total_count: operations.length,
});
