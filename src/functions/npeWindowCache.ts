// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Query, QueryClient } from '@tanstack/react-query';
import { NPE_WINDOW_QUERY_KEY } from '../definitions/NPEData';
import { NPE_PERFORMANCE_WINDOW_QUERY_KEY } from '../definitions/ReportQueryKeys';

/**
 * How many NPE timestep windows the client keeps. Playback visits ten steps a second,
 * so `gcTime` alone let thousands pile up; a step revisited past the cap refetches from
 * the server's index in about a millisecond, so the cap costs almost nothing (#2461).
 */
export const NPE_WINDOW_CACHE_LIMIT = 256;

const NPE_WINDOW_QUERY_KEYS: ReadonlySet<unknown> = new Set([NPE_WINDOW_QUERY_KEY, NPE_PERFORMANCE_WINDOW_QUERY_KEY]);

/**
 * @description Keeps at most `limit` NPE windows cached, dropping the least recently
 * used first. A window counts as used when it is added and whenever a view observes it
 * again, so a revisited step stays. A window something still observes is never dropped.
 * Returns the unsubscribe.
 */
export const limitNpeWindowCache = (queryClient: QueryClient, limit = NPE_WINDOW_CACHE_LIMIT): (() => void) => {
    const queryCache = queryClient.getQueryCache();
    // Insertion order is recency: a use deletes and re-sets its entry, so the first is the oldest.
    const windowsByHash = new Map<string, Query>();

    return queryCache.subscribe((event) => {
        if (!NPE_WINDOW_QUERY_KEYS.has(event.query.queryKey[0])) {
            return;
        }

        if (event.type === 'removed') {
            windowsByHash.delete(event.query.queryHash);
            return;
        }

        if (event.type !== 'added' && event.type !== 'observerAdded') {
            return;
        }

        windowsByHash.delete(event.query.queryHash);
        windowsByHash.set(event.query.queryHash, event.query);

        let excess = windowsByHash.size - limit;
        if (excess <= 0) {
            return;
        }

        // Collected first: each removal notifies this listener, which edits the map.
        const evicted: Query[] = [];
        for (const query of windowsByHash.values()) {
            if (excess === 0) {
                break;
            }
            if (query.getObserversCount() === 0) {
                evicted.push(query);
                excess -= 1;
            }
        }

        for (const query of evicted) {
            queryCache.remove(query);
        }
    });
};
