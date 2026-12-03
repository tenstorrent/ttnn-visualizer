// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient } from '@tanstack/react-query';
import { AllocationKind, BUFFER_TYPE_BY_ALLOCATION_KIND, BufferAllocationKind } from '../definitions/AllocationSizes';
import { Allocation } from '../model/AllocationSizes';
import { BuffersByOperation, OperationDescription } from '../model/APIData';
import {
    BufferAllocationSource,
    getAllocatedTensorId,
    getBufferAllocations,
    getCircularBufferAllocations,
} from './allocationSizes';
import { getUniqueBuffersByOperation } from './lateDeallocation';
import memoiseLatest from './memoiseLatest';

const countAllocations = memoiseLatest(
    (
        operations: OperationDescription[],
        l1: BuffersByOperation[],
        l1Small: BuffersByOperation[],
        dram: BuffersByOperation[],
    ): Allocation[] => {
        const operationsById = new Map<number, OperationDescription>(
            operations.map((operation) => [operation.id, operation]),
        );
        const buffersByKind: [BufferAllocationKind, BuffersByOperation[]][] = [
            [AllocationKind.L1, l1],
            [AllocationKind.L1_SMALL, l1Small],
            [AllocationKind.DRAM, dram],
        ];

        const sources = buffersByKind.map(
            ([kind, buffersByOperation]): BufferAllocationSource => ({
                kind,
                // Merges devices the way the buffer summary plot does, keeping the largest buffer at an address.
                uniqueBuffersByOperation: getUniqueBuffersByOperation(buffersByOperation),
                getTensorId: (operationId, address) =>
                    getAllocatedTensorId(
                        operationsById.get(operationId),
                        address,
                        BUFFER_TYPE_BY_ALLOCATION_KIND[kind],
                    ),
            }),
        );

        return [...getBufferAllocations(sources), ...getCircularBufferAllocations(operations)];
    },
);

// The query payloads the cached allocations derive from, so a query letting go of one can release them.
let sourcePayloads: readonly unknown[] = [];

/** Every allocation over the run, once per set of query results; held here so `dropReportCaches` can reset it without an import cycle. */
const getRunAllocations = (...args: Parameters<typeof countAllocations>): Allocation[] => {
    const allocations = countAllocations(...args);

    // Recorded only once the count returns: a throw leaves the previous result cached, so its payloads must stay recorded.
    sourcePayloads = args;

    return allocations;
};

getRunAllocations.reset = () => {
    sourcePayloads = [];
    countAllocations.reset();
};

/** Releases the allocations once the client holds a payload they derive from no longer, removed (as `gcTime` does) or refetched; returns the unsubscribe. */
export const releaseRunAllocationsWithQueries = (queryClient: QueryClient): (() => void) => {
    const queryCache = queryClient.getQueryCache();

    return queryCache.subscribe((event) => {
        const mayDropPayload =
            event.type === 'removed' || (event.type === 'updated' && event.action.type === 'success');

        if (!mayDropPayload || sourcePayloads.length === 0) {
            return;
        }

        const heldPayloads = new Set(queryCache.getAll().map((query) => query.state.data));

        if (sourcePayloads.some((payload) => !heldPayloads.has(payload))) {
            getRunAllocations.reset();
        }
    });
};

export default getRunAllocations;
