// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useEffect } from 'react';
import { useAtomValue } from 'jotai';
import { activePerformanceReportAtom, activeProfilerReportAtom } from '../store/app';
import { loadPerformanceRoute } from '../routes/routeObjectList';

export const PREFETCH_FALLBACK_DELAY_MS = 2_000;

// Plotly alone, which Operation Details and Buffer Summary chart with. Their own chunks are small.
const loadPlotComponent = () => import('../libs/PlotComponent');

const prefetched = new Set<() => Promise<unknown>>();

/**
 * Starts `load` once the browser is idle, once per page load. A failed prefetch is dropped rather
 * than reloading the tab; the route's own load retries and handles it. Only the request starts at
 * idle: the module evaluates when its fetch completes, so Plotly's evaluation can still land as a
 * long task mid-interaction. The timeout bounds the wait on a page that is never idle.
 */
function usePrefetchWhenIdle(isWanted: boolean, load: () => Promise<unknown>) {
    useEffect(() => {
        if (!isWanted || prefetched.has(load)) {
            return undefined;
        }

        const prefetch = () => {
            prefetched.add(load);
            load().catch(() => {});
        };

        // jsdom and older Safari lack it
        if (typeof window.requestIdleCallback === 'function') {
            const handle = window.requestIdleCallback(prefetch, { timeout: PREFETCH_FALLBACK_DELAY_MS * 2 });

            return () => window.cancelIdleCallback(handle);
        }

        const handle = window.setTimeout(prefetch, PREFETCH_FALLBACK_DELAY_MS);

        return () => window.clearTimeout(handle);
    }, [isWanted, load]);
}

/**
 * Loads the code a loaded report is about to need, so the first visit doesn't wait on it: the
 * Performance page (Plotly included) for a performance report, and Plotly for a memory report.
 * Its own component so `Layout` doesn't re-render on a report switch. #2459
 */
function ReportChunkPrefetch() {
    const hasPerformanceReport = useAtomValue(activePerformanceReportAtom) !== null;
    const hasMemoryReport = useAtomValue(activeProfilerReportAtom) !== null;

    usePrefetchWhenIdle(hasPerformanceReport, loadPerformanceRoute);
    usePrefetchWhenIdle(hasMemoryReport, loadPlotComponent);

    return null;
}

export default ReportChunkPrefetch;
