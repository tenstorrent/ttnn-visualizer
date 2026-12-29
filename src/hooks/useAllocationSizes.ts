// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AxiosError } from 'axios';
import getRunAllocations from '../functions/getRunAllocations';
import { Allocation } from '../model/AllocationSizes';
import { BufferType } from '../model/BufferType';
import { useBuffers, useCircularBufferAllocations, useOperationRecords } from './useAPI';

export interface AllocationSizesState {
    /** Null until every query has settled. */
    allocations: Allocation[] | null;
    isLoading: boolean;
    /** The first failed query's error, or null. */
    error: AxiosError | null;
}

/**
 * Every allocation over the run. Buffers' tensors come from the records the L1 and DRAM tabs read, and CBs from the
 * server, which counts them from the captured graphs, so no graph is downloaded (#2460).
 */
export const useAllocationSizes = (): AllocationSizesState => {
    const operationsQuery = useOperationRecords();
    const l1Query = useBuffers(BufferType.L1, false);
    const l1SmallQuery = useBuffers(BufferType.L1_SMALL, false);
    const dramQuery = useBuffers(BufferType.DRAM, false);
    const circularBuffersQuery = useCircularBufferAllocations();

    const queries = [operationsQuery, l1Query, l1SmallQuery, dramQuery, circularBuffersQuery];
    const error = queries.find((query) => query.error)?.error ?? null;
    const isLoading = queries.some((query) => query.isLoading);

    const operations = operationsQuery.data;
    const l1 = l1Query.data;
    const l1Small = l1SmallQuery.data;
    const dram = dramQuery.data;
    const circularBuffers = circularBuffersQuery.data;

    // The tab unmounts whenever another one opens, so the count is kept across mounts rather than per mount.
    const allocations =
        operations && l1 && l1Small && dram && circularBuffers
            ? getRunAllocations(operations, l1, l1Small, dram, circularBuffers)
            : null;

    return { allocations, isLoading, error };
};
