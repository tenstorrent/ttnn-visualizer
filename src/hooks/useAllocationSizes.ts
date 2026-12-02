// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import { AllocationKind, BufferAllocationKind } from '../definitions/AllocationSizes';
import { getBufferAllocations, getCircularBufferAllocations } from '../functions/allocationSizes';
import { buildTensorsByOperationByAddress, getUniqueBuffersByOperation } from '../functions/lateDeallocation';
import { Allocation } from '../model/AllocationSizes';
import { BuffersByOperation } from '../model/APIData';
import { BufferType } from '../model/BufferType';
import { useBuffers, useOperationsList } from './useAPI';

export interface AllocationSizesState {
    /** Null until every query has settled. */
    allocations: Allocation[] | null;
    isLoading: boolean;
    isError: boolean;
}

/**
 * Every allocation over the whole run. Reuses the whole-run buffer queries the other buffer
 * summary tabs and the peak composition run, and the operations query for circular buffers.
 */
export const useAllocationSizes = (): AllocationSizesState => {
    const operationsQuery = useOperationsList();
    const l1Query = useBuffers(BufferType.L1, false);
    const l1SmallQuery = useBuffers(BufferType.L1_SMALL, false);
    const dramQuery = useBuffers(BufferType.DRAM, false);

    const queries = [operationsQuery, l1Query, l1SmallQuery, dramQuery];
    const isError = queries.some((query) => query.isError);
    const isLoading = queries.some((query) => query.isLoading);

    const operations = operationsQuery.data;
    const l1 = l1Query.data;
    const l1Small = l1SmallQuery.data;
    const dram = dramQuery.data;

    const allocations = useMemo(() => {
        if (!operations || !l1 || !l1Small || !dram) {
            return null;
        }

        const buffersByKind: [BufferAllocationKind, BuffersByOperation[]][] = [
            [AllocationKind.L1, l1],
            [AllocationKind.L1_SMALL, l1Small],
            [AllocationKind.DRAM, dram],
        ];

        const sources = buffersByKind.map(([kind, buffersByOperation]) => {
            // Merges devices the way the buffer summary plot does, keeping the largest buffer at an address.
            const uniqueBuffersByOperation = getUniqueBuffersByOperation(buffersByOperation);

            return {
                kind,
                uniqueBuffersByOperation,
                tensorsByOperationByAddress: buildTensorsByOperationByAddress(operations, uniqueBuffersByOperation),
            };
        });

        return [...getBufferAllocations(sources), ...getCircularBufferAllocations(operations)];
    }, [operations, l1, l1Small, dram]);

    return { allocations, isLoading, isError };
};
