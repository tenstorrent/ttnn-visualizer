// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient } from '@tanstack/react-query';
import { AllocationKind, BUFFER_TYPE_BY_ALLOCATION_KIND, BufferAllocationKind } from '../definitions/AllocationSizes';
import { BUFFERS_BY_OPERATION_QUERY_KEY, OPERATIONS_QUERY_KEY } from '../definitions/ReportQueryKeys';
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

/** Every allocation over the run, once per set of query results; held here so `dropReportCaches` can reset it without an import cycle. */
const getRunAllocations = memoiseLatest(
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

// The queries `useAllocationSizes` reads; a source added there belongs here too.
const SOURCE_QUERY_KEYS: ReadonlySet<unknown> = new Set([OPERATIONS_QUERY_KEY, BUFFERS_BY_OPERATION_QUERY_KEY]);

// A success brings new data, and a setState is how `resetQueries` clears it without removing the query.
const DATA_CHANGING_ACTIONS: ReadonlySet<string> = new Set(['success', 'setState']);

/** Releases the allocations once the client no longer holds one of their source payloads, evicted, reset or refetched; returns the unsubscribe. */
export const releaseRunAllocationsWithQueries = (queryClient: QueryClient): (() => void) => {
    const queryCache = queryClient.getQueryCache();

    return queryCache.subscribe((event) => {
        const sourcePayloads = getRunAllocations.cachedArgs();

        if (sourcePayloads === null) {
            return;
        }

        if (event.type === 'removed') {
            if (sourcePayloads.includes(event.query.state.data)) {
                getRunAllocations.reset();
            }

            return;
        }

        if (
            event.type !== 'updated' ||
            !DATA_CHANGING_ACTIONS.has(event.action.type) ||
            !SOURCE_QUERY_KEYS.has(event.query.queryKey[0])
        ) {
            return;
        }

        const heldPayloads = new Set(
            queryCache
                .findAll({ predicate: (query) => SOURCE_QUERY_KEYS.has(query.queryKey[0]) })
                .map((query) => query.state.data),
        );

        if (sourcePayloads.some((payload) => !heldPayloads.has(payload))) {
            getRunAllocations.reset();
        }
    });
};

export default getRunAllocations;
