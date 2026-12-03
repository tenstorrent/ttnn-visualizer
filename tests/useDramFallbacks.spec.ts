// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useDramFallbacks } from '../src/hooks/useDramFallbacks';
import { useDramFallbackMap } from '../src/hooks/useAPI';
import { DramFallbackSignal } from '../src/definitions/DramFallback';
import { OperationDescription } from '../src/model/APIData';
import { BufferType, StringBufferType } from '../src/model/BufferType';
import { OpIdsMap, mockLinkedReports, resetLinkedReportMocks } from './helpers/linkedReports';
import { makeMemoryConfigArgument, makeOperation, makeTensor } from './helpers/operationDescription';

vi.mock('../src/hooks/useAPI', () => ({
    useOperationSummaries: vi.fn(),
    useOpToPerfIdFiltered: vi.fn(),
    useAllocationFailureDetails: vi.fn(),
    useDramFallbackMap: vi.fn(),
}));

const LINKED: OpIdsMap = [
    { opId: 1, perfId: '1' },
    { opId: 2, perfId: '2' },
    { opId: 3, perfId: '3' },
];

const mockReports = (operations: OperationDescription[] | undefined, opIdsMap: OpIdsMap = LINKED) =>
    mockLinkedReports(operations, opIdsMap);

const dramOutput = makeTensor({ address: 1048576, buffer_type: BufferType.DRAM });
const argumentMismatch = makeOperation({
    id: 3,
    arguments: [makeMemoryConfigArgument(StringBufferType.L1)],
    outputs: [dramOutput],
});

beforeEach(resetLinkedReportMocks);

describe('useDramFallbacks', () => {
    it.each([
        ['before the operations load', undefined],
        ['for a report with no operations', []],
    ])('is empty %s', (_, operations) => {
        mockReports(operations);

        const { result } = renderHook(() => useDramFallbacks());

        expect(result.current.size).toBe(0);
    });

    it('is empty when the reports are not linked, so an unrelated run is never blamed', () => {
        mockReports([argumentMismatch], []);

        const { result } = renderHook(() => useDramFallbacks());

        expect(result.current.size).toBe(0);
        // Nor asks the server for them.
        expect(vi.mocked(useDramFallbackMap)).toHaveBeenCalledWith(false);
    });

    it('finds argument mismatches in the linked memory report', () => {
        mockReports([argumentMismatch]);

        const { result } = renderHook(() => useDramFallbacks());

        expect(result.current.get(3)?.signal).toBe(DramFallbackSignal.ARGUMENT_MISMATCH);
    });

    it('reads retries after a failure the server folded in', () => {
        mockReports([
            makeOperation({
                id: 1,
                name: 'ttnn.linear',
                error: {
                    error_type: 'RuntimeError',
                    error_message:
                        'Out of Memory: Not enough space to allocate 3276800 B L1 buffer across 4 banks, ' +
                        'where each bank needs to store 819200 B, but bank size is only 1382720 B',
                    stack_trace: '',
                    timestamp: '',
                    rank: 0,
                },
            }),
            makeOperation({ id: 2, name: 'ttnn.linear', outputs: [dramOutput] }),
        ]);

        const { result } = renderHook(() => useDramFallbacks());

        expect(result.current.get(2)?.signal).toBe(DramFallbackSignal.RETRY_AFTER_FAILURE);
    });

    // The route feeds the result into the table's enrichment memo, so a fresh map per render
    // would re-enrich every row.
    it('returns the same map when re-rendered', () => {
        mockReports([argumentMismatch]);

        const { result, rerender } = renderHook(() => useDramFallbacks());
        const first = result.current;
        rerender();

        expect(result.current).toBe(first);
    });

    // A disabled query still answers what it cached while the reports were linked. #2460
    it('ignores what the query cached once the reports no longer link', () => {
        mockReports([argumentMismatch]);
        const cached = vi.mocked(useDramFallbackMap)(true);
        expect(cached.data?.size).toBe(1);
        mockReports([argumentMismatch], []);
        vi.mocked(useDramFallbackMap).mockReturnValue(cached);

        const { result } = renderHook(() => useDramFallbacks());

        expect(result.current.size).toBe(0);
    });
});
