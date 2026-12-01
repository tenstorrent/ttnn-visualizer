// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { act, cleanup, render } from '@testing-library/react';
import { Provider, createStore } from 'jotai';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ReportFolder } from '../src/definitions/Reports';

const loadPerformanceRoute = vi.hoisted(() => vi.fn(() => Promise.resolve({})));
const plotComponentImported = vi.hoisted(() => vi.fn());

// The real loaders would import the Performance page and Plotly into jsdom; the Plotly stub records
// each import instead.
vi.mock('../src/routes/routeObjectList', () => ({ loadPerformanceRoute }));
vi.mock('../src/libs/PlotComponent', () => {
    plotComponentImported();

    return { default: () => null };
});

const REPORT_A = { path: 'a', reportName: 'a' } as ReportFolder;
const REPORT_B = { path: 'b', reportName: 'b' } as ReportFolder;

// Fresh module state per test: the component remembers what it prefetched for the page's lifetime.
async function setUp() {
    vi.resetModules();
    const { default: ReportChunkPrefetch, PREFETCH_FALLBACK_DELAY_MS } =
        await import('../src/components/ReportChunkPrefetch');
    const { activePerformanceReportAtom, activeProfilerReportAtom } = await import('../src/store/app');
    const store = createStore();
    const view = render(
        <Provider store={store}>
            <ReportChunkPrefetch />
        </Provider>,
    );

    return { store, view, activePerformanceReportAtom, activeProfilerReportAtom, PREFETCH_FALLBACK_DELAY_MS };
}

beforeEach(() => {
    vi.useFakeTimers();
    loadPerformanceRoute.mockClear();
    loadPerformanceRoute.mockImplementation(() => Promise.resolve({}));
    plotComponentImported.mockClear();
});

afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
});

describe('ReportChunkPrefetch', () => {
    it('prefetches nothing without an active report', async () => {
        await setUp();

        await act(() => vi.advanceTimersByTimeAsync(10_000));

        expect(loadPerformanceRoute).not.toHaveBeenCalled();
        expect(plotComponentImported).not.toHaveBeenCalled();
    });

    it('prefetches the Performance page once a performance report is active, after the delay', async () => {
        const { store, activePerformanceReportAtom, PREFETCH_FALLBACK_DELAY_MS } = await setUp();

        act(() => store.set(activePerformanceReportAtom, REPORT_A));
        await act(() => vi.advanceTimersByTimeAsync(PREFETCH_FALLBACK_DELAY_MS - 1));
        expect(loadPerformanceRoute).not.toHaveBeenCalled();

        await act(() => vi.advanceTimersByTimeAsync(1));
        expect(loadPerformanceRoute).toHaveBeenCalledOnce();
        expect(plotComponentImported).not.toHaveBeenCalled();
    });

    it('prefetches Plotly once a memory report is active', async () => {
        const { store, activeProfilerReportAtom, PREFETCH_FALLBACK_DELAY_MS } = await setUp();

        act(() => store.set(activeProfilerReportAtom, REPORT_A));
        await act(() => vi.advanceTimersByTimeAsync(PREFETCH_FALLBACK_DELAY_MS));

        expect(plotComponentImported).toHaveBeenCalledOnce();
        expect(loadPerformanceRoute).not.toHaveBeenCalled();
    });

    it('cancels a prefetch that has not started when it unmounts', async () => {
        const { store, view, activePerformanceReportAtom, PREFETCH_FALLBACK_DELAY_MS } = await setUp();

        act(() => store.set(activePerformanceReportAtom, REPORT_A));
        view.unmount();
        await act(() => vi.advanceTimersByTimeAsync(PREFETCH_FALLBACK_DELAY_MS * 2));

        expect(loadPerformanceRoute).not.toHaveBeenCalled();
    });

    it('prefetches once per page load, however often the report changes', async () => {
        const { store, activePerformanceReportAtom, PREFETCH_FALLBACK_DELAY_MS } = await setUp();

        act(() => store.set(activePerformanceReportAtom, REPORT_A));
        await act(() => vi.advanceTimersByTimeAsync(PREFETCH_FALLBACK_DELAY_MS));
        // Clearing the report in between re-runs the effect, so only the page-load guard stops a second prefetch
        act(() => store.set(activePerformanceReportAtom, null));
        await act(() => vi.advanceTimersByTimeAsync(PREFETCH_FALLBACK_DELAY_MS));
        act(() => store.set(activePerformanceReportAtom, REPORT_B));
        await act(() => vi.advanceTimersByTimeAsync(PREFETCH_FALLBACK_DELAY_MS));

        expect(loadPerformanceRoute).toHaveBeenCalledOnce();
    });

    it('waits for idle where the browser has requestIdleCallback, and cancels it on unmount', async () => {
        const requestIdleCallback = vi.fn((callback: IdleRequestCallback) => {
            idleCallback = callback;

            return 7;
        });
        const cancelIdleCallback = vi.fn();
        let idleCallback: IdleRequestCallback | undefined;
        vi.stubGlobal('requestIdleCallback', requestIdleCallback);
        vi.stubGlobal('cancelIdleCallback', cancelIdleCallback);

        const { store, view, activePerformanceReportAtom } = await setUp();
        act(() => store.set(activePerformanceReportAtom, REPORT_A));

        expect(requestIdleCallback).toHaveBeenCalledWith(expect.any(Function), { timeout: expect.any(Number) });
        expect(loadPerformanceRoute).not.toHaveBeenCalled();

        view.unmount();
        expect(cancelIdleCallback).toHaveBeenCalledWith(7);

        idleCallback?.({} as IdleDeadline);
        expect(loadPerformanceRoute).toHaveBeenCalledOnce();
    });

    it('drops a failed prefetch rather than reloading the tab', async () => {
        const reload = vi.fn();
        vi.stubGlobal('location', { ...window.location, reload });
        loadPerformanceRoute.mockImplementation(() => Promise.reject(new TypeError('Failed to fetch')));
        const { store, activePerformanceReportAtom, PREFETCH_FALLBACK_DELAY_MS } = await setUp();

        act(() => store.set(activePerformanceReportAtom, REPORT_A));
        await act(() => vi.advanceTimersByTimeAsync(PREFETCH_FALLBACK_DELAY_MS));

        expect(loadPerformanceRoute).toHaveBeenCalledOnce();
        expect(reload).not.toHaveBeenCalled();
    });
});
