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

// The query payloads the cached allocations derive from, so removing one of those queries can release them.
let sources: readonly unknown[] = [];

/** Every allocation over the run, once per set of query results; held here so `dropReportCaches` can reset it without an import cycle. */
const getRunAllocations = (...args: Parameters<typeof countAllocations>): Allocation[] => {
    sources = args;

    return countAllocations(...args);
};

getRunAllocations.reset = () => {
    sources = [];
    countAllocations.reset();
};

/** Releases the allocations when the client removes a query they derive from, so they don't outlive its `gcTime`. */
export const releaseRunAllocationsWithQueries = (queryClient: QueryClient) =>
    queryClient.getQueryCache().subscribe((event) => {
        if (event.type === 'removed' && sources.includes(event.query.state.data)) {
            getRunAllocations.reset();
        }
    });

export default getRunAllocations;
