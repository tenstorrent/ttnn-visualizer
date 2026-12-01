// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useEffect } from 'react';
import { useAtomValue } from 'jotai';
import { activePerformanceReportAtom } from '../store/app';
import { loadPerformanceRoute } from '../routes/routeObjectList';

const PREFETCH_FALLBACK_DELAY_MS = 2_000;

let hasPrefetched = false;

/**
 * Loads the Performance page's chunk, Plotly included, once a performance report is active, so the
 * first visit doesn't wait on it. It runs when the browser is idle: `import()` evaluates the module,
 * so Plotly's evaluation lands there rather than on the click. Its own component so `Layout` doesn't
 * re-render on a report switch. A failed prefetch is dropped rather than reloading the tab; the
 * route's own load retries and handles it.
 */
function PerformanceRoutePrefetch() {
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);

    useEffect(() => {
        if (!activePerformanceReport || hasPrefetched) {
            return undefined;
        }

        const prefetch = () => {
            hasPrefetched = true;
            loadPerformanceRoute().catch(() => {});
        };

        // Safari has no requestIdleCallback
        if (typeof window.requestIdleCallback === 'function') {
            const handle = window.requestIdleCallback(prefetch);

            return () => window.cancelIdleCallback(handle);
        }

        const handle = window.setTimeout(prefetch, PREFETCH_FALLBACK_DELAY_MS);

        return () => window.clearTimeout(handle);
    }, [activePerformanceReport]);

    return null;
}

export default PerformanceRoutePrefetch;
