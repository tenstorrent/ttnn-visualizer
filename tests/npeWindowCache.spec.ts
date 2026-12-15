// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient, QueryKey, QueryObserver } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { NPE_WINDOW_CACHE_LIMIT, limitNpeWindowCache } from '../src/functions/npeWindowCache';
import { applyReportQueryLifetimes } from '../src/functions/reportQueryLifetimes';
import { NPE_SUMMARY_QUERY_KEY, NPE_WINDOW_QUERY_KEY } from '../src/definitions/NPEData';
import { NPE_PERFORMANCE_WINDOW_QUERY_KEY } from '../src/definitions/ReportQueryKeys';

const LIMIT = 3;
const uploadWindow = (t: number): QueryKey => [NPE_WINDOW_QUERY_KEY, 'instance', 'trace.json', t];
const performanceWindow = (t: number): QueryKey => [
    NPE_PERFORMANCE_WINDOW_QUERY_KEY,
    'instance',
    'local',
    'run',
    'trace.json',
    t,
];

const stops: (() => void)[] = [];

const makeClient = (limit = LIMIT) => {
    const queryClient = new QueryClient();
    stops.push(limitNpeWindowCache(queryClient, limit));
    return queryClient;
};

const cachedTimesteps = (queryClient: QueryClient) =>
    queryClient
        .getQueryCache()
        .getAll()
        .map((query) => query.queryKey.at(-1));

// Observing a query is what a view's useQuery does when it revisits a step.
const observe = (queryClient: QueryClient, queryKey: QueryKey) => {
    const observer = new QueryObserver(queryClient, { queryKey, queryFn: () => ({}), staleTime: Infinity });
    return observer.subscribe(() => {});
};

afterEach(() => {
    stops.splice(0).forEach((stop) => stop());
});

describe('limitNpeWindowCache', () => {
    it('drops the least recently used windows past the limit', () => {
        const queryClient = makeClient();

        [0, 1, 2, 3, 4].forEach((t) => queryClient.setQueryData(uploadWindow(t), { t }));

        expect(cachedTimesteps(queryClient)).toEqual([2, 3, 4]);
    });

    it('keeps a revisited window and drops the next oldest instead', () => {
        const queryClient = makeClient();
        [0, 1, 2].forEach((t) => queryClient.setQueryData(uploadWindow(t), { t }));

        observe(queryClient, uploadWindow(0))();
        queryClient.setQueryData(uploadWindow(3), { t: 3 });

        expect(cachedTimesteps(queryClient).sort()).toEqual([0, 2, 3]);
    });

    it('never drops a window something still observes', () => {
        const queryClient = makeClient();
        queryClient.setQueryData(uploadWindow(0), { t: 0 });
        const unsubscribe = observe(queryClient, uploadWindow(0));

        [1, 2, 3, 4].forEach((t) => queryClient.setQueryData(uploadWindow(t), { t }));

        expect(cachedTimesteps(queryClient)).toContain(0);
        expect(cachedTimesteps(queryClient)).toHaveLength(LIMIT);
        unsubscribe();
    });

    it("caps a performance report's windows too, counted with an upload's", () => {
        const queryClient = makeClient();

        queryClient.setQueryData(uploadWindow(0), { t: 0 });
        [1, 2, 3].forEach((t) => queryClient.setQueryData(performanceWindow(t), { t }));

        expect(cachedTimesteps(queryClient)).toEqual([1, 2, 3]);
    });

    it('leaves every other query alone', () => {
        const queryClient = makeClient(1);
        queryClient.setQueryData([NPE_SUMMARY_QUERY_KEY, 'instance', 'trace.json'], {});
        queryClient.setQueryData(['get-operations', 'report'], {});

        [0, 1].forEach((t) => queryClient.setQueryData(uploadWindow(t), { t }));

        expect(cachedTimesteps(queryClient)).toEqual(['trace.json', 'report', 1]);
    });

    it('forgets windows removed elsewhere, as a report switch removes them', () => {
        const queryClient = makeClient();
        [0, 1, 2].forEach((t) => queryClient.setQueryData(uploadWindow(t), { t }));
        queryClient.removeQueries({ queryKey: [NPE_WINDOW_QUERY_KEY] });
        const remove = vi.spyOn(queryClient.getQueryCache(), 'remove');

        [3, 4, 5].forEach((t) => queryClient.setQueryData(uploadWindow(t), { t }));

        // Still counted, the removed windows would be evicted again, holding the cap's slots.
        expect(remove).not.toHaveBeenCalled();
        queryClient.setQueryData(uploadWindow(6), { t: 6 });
        expect(cachedTimesteps(queryClient)).toEqual([4, 5, 6]);
    });

    it("is part of the app client's report lifetimes", () => {
        const queryClient = new QueryClient();
        stops.push(applyReportQueryLifetimes(queryClient));

        for (let t = 0; t <= NPE_WINDOW_CACHE_LIMIT; t += 1) {
            queryClient.setQueryData(uploadWindow(t), { t });
        }

        expect(queryClient.getQueryCache().getAll()).toHaveLength(NPE_WINDOW_CACHE_LIMIT);
    });

    it("stops capping when the report lifetimes' stop is called", () => {
        const queryClient = new QueryClient();
        applyReportQueryLifetimes(queryClient)();

        for (let t = 0; t <= NPE_WINDOW_CACHE_LIMIT; t += 1) {
            queryClient.setQueryData(uploadWindow(t), { t });
        }

        expect(queryClient.getQueryCache().getAll()).toHaveLength(NPE_WINDOW_CACHE_LIMIT + 1);
    });
});
