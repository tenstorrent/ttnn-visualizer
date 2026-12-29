// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import React from 'react';
import { renderHook } from '@testing-library/react';
import { AxiosError } from 'axios';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useL1PeakDecomposition } from '../src/hooks/useL1PeakDecomposition';
import { useL1Peak } from '../src/hooks/useAPI';
import { L1PeakPrecision, L1PeakStatus } from '../src/definitions/L1PeakDecomposition';
import { L1PeakResponse } from '../src/model/L1PeakDecomposition';
import { activeProfilerReportAtom } from '../src/store/app';
import { AtomProvider } from './helpers/atomProvider';

// The replay itself runs on the server since #2460: `test_agent_failure_adapter_parity.py`
// holds the route to what this hook used to compute from the whole operations list, and
// `agentFailureParity.spec.ts` holds the server's port to the app's functions.
vi.mock('../src/hooks/useAPI', () => ({ useL1Peak: vi.fn() }));

const RESPONSE: L1PeakResponse = {
    operations: [
        {
            operationId: 1,
            totalBytes: 100,
            circularBufferBytes: 100,
            intermediateTensorBytes: 0,
            persistentTensorBytes: 0,
            staleTensorBytes: 0,
            precision: L1PeakPrecision.EXACT,
            reconciledAwayCount: 0,
        },
    ],
    top: [],
    peak: null,
    capacityBytes: 1_000_000,
    exceedsCapacity: false,
    reconciledAwayCount: 0,
    unattributableStaleAddressCount: 7,
    deviceCount: 1,
};

const mockQuery = (query: { data?: L1PeakResponse; error?: AxiosError | null; isLoading?: boolean }) =>
    vi.mocked(useL1Peak).mockReturnValue({ data: undefined, error: null, isLoading: false, ...query } as never);

const render = (hasReport = true) =>
    renderHook(() => useL1PeakDecomposition(), {
        wrapper: ({ children }: { children: React.ReactNode }) => (
            <AtomProvider initialValues={[[activeProfilerReportAtom, hasReport ? ({ path: 'r' } as never) : null]]}>
                {children}
            </AtomProvider>
        ),
    });

describe('useL1PeakDecomposition', () => {
    beforeEach(() => vi.clearAllMocks());

    it('reports Unavailable when no report is selected', () => {
        mockQuery({ data: RESPONSE });

        expect(render(false).result.current).toMatchObject({ status: L1PeakStatus.UNAVAILABLE, data: null });
    });

    it('reports Loading until the replay arrives', () => {
        mockQuery({ isLoading: true });

        expect(render().result.current).toMatchObject({ status: L1PeakStatus.LOADING, data: null });
    });

    it('reports Error with its cause rather than an empty decomposition when the route fails', () => {
        // The route refuses a report without a devices row (422), which once read as a
        // replay at the default bank count with no budget.
        const error = new AxiosError('Request failed with status code 422');
        mockQuery({ error });

        expect(render().result.current).toMatchObject({ status: L1PeakStatus.ERROR, data: null, error });
    });

    it('reports Error even while stale data from an earlier answer is held', () => {
        mockQuery({ data: RESPONSE, error: new AxiosError('boom') });

        expect(render().result.current.status).toBe(L1PeakStatus.ERROR);
    });

    it("passes the server's answer through when it arrives", () => {
        mockQuery({ data: RESPONSE });

        expect(render().result.current).toEqual({
            status: L1PeakStatus.READY,
            data: RESPONSE,
            error: null,
            unattributableStaleAddressCount: 7,
        });
    });
});
