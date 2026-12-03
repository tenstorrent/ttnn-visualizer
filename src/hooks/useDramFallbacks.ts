// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { DramFallback } from '../model/DramFallback';
import { isMemoryReportLinked } from '../functions/linkableDeviceOperations';
import { useDramFallbackMap, useOpToPerfIdFiltered, useOperationSummaries } from './useAPI';

const EMPTY_RESULT: Map<number, DramFallback> = new Map<number, DramFallback>();

/**
 * Likely DRAM fallbacks in the active memory report, keyed by operation id.
 *
 * Empty unless the memory report is linked to the performance report, as for
 * `useAllocationFailures`: a fallback from an unrelated run would be blamed on this one,
 * and nothing reading the map should have to re-check the link itself.
 * The server infers them (`GET /api/dram-fallbacks`), allocation failures included, so the
 * view downloads no operation's tensors or arguments.
 */
export const useDramFallbacks = (): Map<number, DramFallback> => {
    const { data: operationSummaries } = useOperationSummaries();
    // Only whether the reports link matters here, not the mapping, so a re-match does not refetch.
    const isLinked = isMemoryReportLinked(operationSummaries, useOpToPerfIdFiltered());
    const { data: fallbacks } = useDramFallbackMap(isLinked);

    return isLinked && fallbacks ? fallbacks : EMPTY_RESULT;
};
