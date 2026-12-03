// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import { AllocationFailure, AllocationFailureDetail, AllocationFailureListing } from '../model/AllocationFailure';
import { isMemoryReportLinked } from '../functions/linkableDeviceOperations';
import { OpPerfLink } from '../model/DeviceOperationMapping';
import { useAllocationFailureDetails, useOpToPerfIdFiltered, useOperationSummaries } from './useAPI';

export interface AllocationFailures {
    listings: AllocationFailureListing[];
    allocationFailureByOpId: Map<number, AllocationFailure>;
}

const EMPTY_RESULT: AllocationFailures = Object.freeze({
    listings: [],
    allocationFailureByOpId: new Map<number, AllocationFailure>(),
});

const countLinkedRowsByOpId = (opIdsMap: OpPerfLink[]): Map<number, number> => {
    const countByOpId = new Map<number, number>();

    for (const { opId, perfId } of opIdsMap) {
        if (perfId !== undefined) {
            countByOpId.set(opId, (countByOpId.get(opId) ?? 0) + 1);
        }
    }

    return countByOpId;
};

/**
 * Allocation failures recorded in the active memory report, for the performance view. The
 * server parses them (`GET /api/allocation-failures`), so the view downloads no captured graph.
 *
 * Empty unless the memory report is linked to the performance report: a failure from an
 * unrelated run would be blamed on this one. The link is the pinned one, so the answer
 * does not move with the table's view filters. Rows are counted through the table's own
 * lookup, so with devices unmerged the count matches the rows the table flags. Takes that
 * lookup as an argument so the route builds the per-device lookup once.
 */
export const useAllocationFailures = (perfTableOpIdsMap: OpPerfLink[]): AllocationFailures => {
    const { data: operationSummaries } = useOperationSummaries();
    const opIdsMap = useOpToPerfIdFiltered();
    const isLinked = isMemoryReportLinked(operationSummaries, opIdsMap);
    const { data: failureDetails } = useAllocationFailureDetails(isLinked);

    // Apart from the row counts, so a merge toggle keeps the failure map.
    const failures = useMemo(() => {
        if (!isLinked || !failureDetails?.length) {
            return null;
        }

        const ranDeviceOperationCountByOpId = countLinkedRowsByOpId(opIdsMap);
        const details: (AllocationFailureDetail & { ranDeviceOperationCount: number })[] = [];
        const allocationFailureByOpId = new Map<number, AllocationFailure>();

        for (const detail of failureDetails) {
            const { operationId } = detail.failure;

            allocationFailureByOpId.set(operationId, detail.failure);
            details.push({
                ...detail,
                ranDeviceOperationCount: ranDeviceOperationCountByOpId.get(operationId) ?? 0,
            });
        }

        return { details, allocationFailureByOpId };
    }, [isLinked, failureDetails, opIdsMap]);

    return useMemo(() => {
        if (!failures) {
            return EMPTY_RESULT;
        }

        const linkedRowCountByOpId = countLinkedRowsByOpId(perfTableOpIdsMap);

        return {
            listings: failures.details.map((detail) => ({
                ...detail,
                linkedRowCount: linkedRowCountByOpId.get(detail.failure.operationId) ?? 0,
            })),
            allocationFailureByOpId: failures.allocationFailureByOpId,
        };
    }, [failures, perfTableOpIdsMap]);
};
