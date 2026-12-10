// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { vi } from 'vitest';
import {
    PerformanceReportResponse,
    useAllocationFailureDetails,
    useDramFallbackMap,
    useLinkedPerformanceReport,
    useOpToPerfIdFiltered,
    useOperationSummaries,
} from '../../src/hooks/useAPI';
import { getAllocationFailureDetail } from '../../src/functions/parseAllocationFailure';
import { getDramFallbacks } from '../../src/functions/getDramFallbacks';
import { AllocationFailureDetail } from '../../src/model/AllocationFailure';
import { OperationDescription } from '../../src/model/APIData';
import { PerfTableRow } from '../../src/model/PerfTable';
import { toOperationSummary } from './operationSummaries';

export type OpIdsMap = ReturnType<typeof useOpToPerfIdFiltered>;

/**
 * Stubs the memory report's operations and its link to the performance report. The summaries,
 * allocation failures and DRAM fallbacks the routes would serve are derived from `operations`
 * with the app's own functions, which the parity goldens hold the server's ports to (#2460). The
 * failure and fallback hooks answer only when enabled, as a disabled query does. The calling spec
 * must `vi.mock('../src/hooks/useAPI')` with each hook as `vi.fn()`: `vi.mock` is hoisted per
 * file, so it cannot live here.
 */
export const mockLinkedReports = (operations: OperationDescription[] | undefined, opIdsMap: OpIdsMap) => {
    const details = operations
        ?.map(getAllocationFailureDetail)
        .filter((detail): detail is AllocationFailureDetail => detail !== null);
    // Lazy, so a spec whose fixtures carry no tensors or arguments never computes them.
    const getFallbacks = () =>
        operations &&
        getDramFallbacks(operations, new Map((details ?? []).map(({ failure }) => [failure.operationId, failure])));
    let fallbacks: ReturnType<typeof getFallbacks>;

    vi.mocked(useOperationSummaries).mockReturnValue({
        data: operations?.map(toOperationSummary),
    } as ReturnType<typeof useOperationSummaries>);
    vi.mocked(useOpToPerfIdFiltered).mockReturnValue(opIdsMap);
    vi.mocked(useAllocationFailureDetails).mockImplementation(
        (enabled) => ({ data: enabled ? details : undefined }) as ReturnType<typeof useAllocationFailureDetails>,
    );
    vi.mocked(useDramFallbackMap).mockImplementation((enabled) => {
        if (enabled && fallbacks === undefined) {
            fallbacks = getFallbacks();
        }

        return { data: enabled ? fallbacks : undefined } as ReturnType<typeof useDramFallbackMap>;
    });
};

export const resetLinkedReportMocks = () => {
    vi.mocked(useOperationSummaries).mockReset();
    vi.mocked(useOpToPerfIdFiltered).mockReset();
    vi.mocked(useAllocationFailureDetails).mockReset();
    vi.mocked(useDramFallbackMap).mockReset();
};

/** Stubs the linked performance report (`undefined` rows: still loading); mock its hook as a `vi.fn()`, as above. */
export const mockLinkedPerformanceReport = (
    rows: PerfTableRow[] | undefined,
    envelope: Partial<PerformanceReportResponse> = {},
) =>
    vi
        .mocked(useLinkedPerformanceReport)
        .mockReturnValue({ data: rows && { report: rows, ...envelope } } as ReturnType<
            typeof useLinkedPerformanceReport
        >);
