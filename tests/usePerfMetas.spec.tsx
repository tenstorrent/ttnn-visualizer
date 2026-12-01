// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Device metadata and comparison rows never go stale, and a report name means a
 * different report in another location or folder, so a namesake picked after a
 * switch is asked for afresh rather than given the earlier report's architecture,
 * core count or rows (#2433).
 */

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Provider, createStore } from 'jotai';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { usePerfMeta, usePerfMetas, usePerformanceComparisonReport } from '../src/hooks/useAPI';
import {
    activePerformanceReportAtom,
    comparisonPerformanceReportDirectoryAtom,
    comparisonPerformanceReportListAtom,
    performanceReportLocationAtom,
} from '../src/store/app';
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

const renderWithStore = <Result,>(store: ReturnType<typeof createStore>, hook: () => Result) => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    return renderHook(hook, {
        wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        ),
    });
};

beforeEach(() => {
    // Reset rather than cleared, so a reply one test left unread is not the next one's first.
    vi.mocked(axiosInstance.get)
        .mockReset()
        .mockResolvedValueOnce({ data: metaWithCores(64) })
        .mockResolvedValueOnce({ data: metaWithCores(130) });
});

afterEach(cleanup);

describe('usePerfMetas', () => {
    it.each([
        ['location', ReportLocation.REMOTE, '/synced/remote-host', ReportLocation.LOCAL, '/data/performance-reports'],
        // Two folders at one location, as an upload and a report opened by path will be (#2119).
        ['folder', ReportLocation.LOCAL, '/data/performance-reports', ReportLocation.LOCAL, '/tmp/runs'],
    ])(
        'asks again for a namesake picked in another %s',
        async (_label, fromLocation, fromDirectory, toLocation, toDirectory) => {
            const store = createStore();
            store.set(performanceReportLocationAtom, fromLocation);
            store.set(comparisonPerformanceReportDirectoryAtom, fromDirectory);
            const { result } = renderWithStore(store, () => usePerfMetas(NAMES));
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

describe('usePerfMeta', () => {
    it('asks again for the active report after a switch, without a name', async () => {
        const store = createStore();
        store.set(performanceReportLocationAtom, ReportLocation.LOCAL);
        store.set(activePerformanceReportAtom, { path: 'run-a', reportName: 'run-a' });
        const { result } = renderWithStore(store, () => usePerfMeta());
        await waitFor(() => expect(result.current.data).toEqual(metaWithCores(64)));

        act(() => store.set(activePerformanceReportAtom, { path: 'run-b', reportName: 'run-b' }));

        await waitFor(() => expect(result.current.data).toEqual(metaWithCores(130)));
        expect(axiosInstance.get).toHaveBeenCalledTimes(2);
    });

    // A synced report and a local upload of the same run share a folder name, and picking
    // a local report does not clear the cache, so only the location tells the two apart.
    it.each([['shared'], [undefined]])(
        'asks again for the active report after a switch to a local namesake (name: %s)',
        async (name) => {
            const store = createStore();
            store.set(performanceReportLocationAtom, ReportLocation.REMOTE);
            store.set(activePerformanceReportAtom, {
                path: '/remote/shared',
                reportName: 'shared',
                syncedName: 'shared',
            });
            const { result } = renderWithStore(store, () => usePerfMeta(name));
            await waitFor(() => expect(result.current.data).toEqual(metaWithCores(64)));

            act(() => {
                store.set(activePerformanceReportAtom, { path: 'shared', reportName: 'shared' });
                store.set(performanceReportLocationAtom, ReportLocation.LOCAL);
            });

            await waitFor(() => expect(result.current.data).toEqual(metaWithCores(130)));
            expect(axiosInstance.get).toHaveBeenCalledTimes(2);
        },
    );

    // A comparison table's footer reads its report by name.
    it('asks again for a comparison namesake picked in another local folder', async () => {
        const store = createStore();
        store.set(performanceReportLocationAtom, ReportLocation.LOCAL);
        store.set(activePerformanceReportAtom, { path: 'active', reportName: 'active' });
        store.set(comparisonPerformanceReportDirectoryAtom, '/data/performance-reports');
        const { result } = renderWithStore(store, () => usePerfMeta('shared'));
        await waitFor(() => expect(result.current.data).toEqual(metaWithCores(64)));

        act(() => store.set(comparisonPerformanceReportDirectoryAtom, '/tmp/runs'));

        await waitFor(() => expect(result.current.data).toEqual(metaWithCores(130)));
        expect(axiosInstance.get).toHaveBeenCalledTimes(2);
    });
});

// The comparison rows are keyed as the metadata is, so the same switch asks for them again.
describe('usePerformanceComparisonReport', () => {
    it('asks again for comparisons picked in another folder at the same location', async () => {
        const store = createStore();
        store.set(performanceReportLocationAtom, ReportLocation.LOCAL);
        store.set(activePerformanceReportAtom, { path: 'active', reportName: 'active' });
        store.set(comparisonPerformanceReportListAtom, NAMES);
        store.set(comparisonPerformanceReportDirectoryAtom, '/data/performance-reports');
        const { result } = renderWithStore(store, () => usePerformanceComparisonReport());
        await waitFor(() => expect(result.current.data).toEqual([metaWithCores(64)]));

        act(() => store.set(comparisonPerformanceReportDirectoryAtom, '/tmp/runs'));

        await waitFor(() => expect(result.current.data).toEqual([metaWithCores(130)]));
        expect(axiosInstance.get).toHaveBeenCalledTimes(2);
    });
});
