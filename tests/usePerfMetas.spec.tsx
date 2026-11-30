// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Device metadata never goes stale, and a report name means a different report in
 * another location or folder, so a namesake picked after a switch is asked for
 * afresh rather than given the earlier report's architecture and core count (#2433).
 */

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Provider, createStore } from 'jotai';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { usePerfMetas } from '../src/hooks/useAPI';
import { comparisonPerformanceReportDirectoryAtom, performanceReportLocationAtom } from '../src/store/app';
import axiosInstance from '../src/libs/axiosInstance';
import { ReportLocation } from '../src/definitions/Reports';

vi.mock('../src/libs/axiosInstance', () => ({
    default: {
        get: vi.fn(),
    },
    getOrCreateInstanceId: () => 'test-instance',
}));

const NAMES = ['shared'];
const metaWithCores = (maxCores: number) => ({ architecture: null, frequency: null, max_cores: maxCores });

const renderWithStore = (store: ReturnType<typeof createStore>) => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    return renderHook(() => usePerfMetas(NAMES), {
        wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        ),
    });
};

beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(axiosInstance.get)
        .mockResolvedValueOnce({ data: metaWithCores(64) })
        .mockResolvedValueOnce({ data: metaWithCores(130) });
});

afterEach(cleanup);

describe('usePerfMetas', () => {
    it.each([
        ['location', ReportLocation.REMOTE, '/synced/remote-host', ReportLocation.LOCAL, '/data/performance-reports'],
        // An uploaded report and one opened by path are both local.
        ['folder', ReportLocation.LOCAL, '/data/performance-reports', ReportLocation.LOCAL, '/tmp/runs'],
    ])(
        'asks again for a namesake picked in another %s',
        async (_label, fromLocation, fromDirectory, toLocation, toDirectory) => {
            const store = createStore();
            store.set(performanceReportLocationAtom, fromLocation);
            store.set(comparisonPerformanceReportDirectoryAtom, fromDirectory);
            const { result } = renderWithStore(store);
            await waitFor(() => expect(result.current).toEqual([metaWithCores(64)]));

            act(() => {
                store.set(performanceReportLocationAtom, toLocation);
                store.set(comparisonPerformanceReportDirectoryAtom, toDirectory);
            });

            await waitFor(() => expect(result.current).toEqual([metaWithCores(130)]));
            expect(axiosInstance.get).toHaveBeenCalledTimes(2);
        },
    );
});
