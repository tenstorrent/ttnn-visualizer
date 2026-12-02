// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import { AxiosError } from 'axios';
import { AllocationKind, BUFFER_TYPE_BY_ALLOCATION_KIND, BufferAllocationKind } from '../definitions/AllocationSizes';
import {
    BufferAllocationSource,
    getAllocatedTensorId,
    getBufferAllocations,
    getCircularBufferAllocations,
} from '../functions/allocationSizes';
import { getUniqueBuffersByOperation } from '../functions/lateDeallocation';
import { Allocation } from '../model/AllocationSizes';
import { BuffersByOperation, OperationDescription } from '../model/APIData';
import { BufferType } from '../model/BufferType';
import { useBuffers, useOperationsList } from './useAPI';

export interface AllocationSizesState {
    /** Null until every query has settled. */
    allocations: Allocation[] | null;
    isLoading: boolean;
    /** The first failed query's error, or null. */
    error: AxiosError | null;
}

/** Every allocation over the run, read from the whole-run queries the other buffer summary tabs share. */
export const useAllocationSizes = (): AllocationSizesState => {
    const operationsQuery = useOperationsList();
    const l1Query = useBuffers(BufferType.L1, false);
    const l1SmallQuery = useBuffers(BufferType.L1_SMALL, false);
    const dramQuery = useBuffers(BufferType.DRAM, false);

    const queries = [operationsQuery, l1Query, l1SmallQuery, dramQuery];
    const error = queries.find((query) => query.error)?.error ?? null;
    const isLoading = queries.some((query) => query.isLoading);

    const operations = operationsQuery.data;
    const l1 = l1Query.data;
    const l1Small = l1SmallQuery.data;
    const dram = dramQuery.data;

    const allocations = useMemo(() => {
        if (!operations || !l1 || !l1Small || !dram) {
            return null;
        }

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
    }, [operations, l1, l1Small, dram]);

    return { allocations, isLoading, error };
};
