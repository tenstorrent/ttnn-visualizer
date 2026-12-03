// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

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

/** Every allocation over the run, once per memory report; held here so `dropReportCaches` can reset it without an import cycle. */
const countRunAllocations = memoiseLatest(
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

export default countRunAllocations;
