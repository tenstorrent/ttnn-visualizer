// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AxiosError } from 'axios';
import getRunAllocations from '../functions/getRunAllocations';
import { Allocation } from '../model/AllocationSizes';
import { BufferType } from '../model/BufferType';
import { useBuffers, useOperationsList } from './useAPI';

export interface AllocationSizesState {
    /** Null until every query has settled. */
    allocations: Allocation[] | null;
    isLoading: boolean;
    /** The first failed query's error, or null. */
    error: AxiosError | null;
}

/**
 * Every allocation over the run. CBs come from the captured graphs, so this reads the whole operations list, as the
 * Peak tab does, rather than the records the L1 and DRAM tabs read (#2460).
 */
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

    // The tab unmounts whenever another one opens, so the count is kept across mounts rather than per mount.
    const allocations = operations && l1 && l1Small && dram ? getRunAllocations(operations, l1, l1Small, dram) : null;

    return { allocations, isLoading, error };
};
