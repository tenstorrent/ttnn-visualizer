// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import React from 'react';
import { Provider, createStore } from 'jotai';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AxiosError, HttpStatusCode } from 'axios';
import { fetchNpeText, useNPETimelineFile, useNpe, useNpeSummary, useNpeWindow } from '../src/hooks/useAPI';
import axiosInstance from '../src/libs/axiosInstance';
import Endpoints from '../src/definitions/Endpoints';
import {
    NPE_QUERY_KEY,
    NPE_SUMMARY_QUERY_KEY,
    NPE_WINDOW_QUERY_KEY,
    NpeClientErrorKind,
    NpeTraceOrigin,
} from '../src/definitions/NPEData';
import {
    NPE_PERFORMANCE_SUMMARY_QUERY_KEY,
    NPE_PERFORMANCE_WINDOW_QUERY_KEY,
    NPE_TIMELINE_QUERY_KEY,
} from '../src/definitions/ReportQueryKeys';
import { activePerformanceReportAtom, performanceReportLocationAtom } from '../src/store/app';
import { ReportLocation } from '../src/definitions/Reports';
import { DeviceArchitecture } from '../src/definitions/DeviceArchitecture';
import { NoCID } from '../src/model/NPEModel';
import { minimalValidNpeData, summary as validSummary } from './helpers/npeFixtures';

const h = vi.hoisted(() => ({
    instanceId: 'test-instance',
}));

vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn() },
    getOrCreateInstanceId: () => h.instanceId,
}));

const mockedGet = vi.mocked(axiosInstance.get);

// A fresh client per render so cached results don't bleed across cases; retry off
// so a rejected fetch settles to `isError` immediately.
const makeClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
const makeWrapper = (client = makeClient()) => {
    return ({ children }: { children: React.ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
};

const validWindow = {
    t: 1,
    transfers: [],
    timestep: {
        active_transfers: [],
        link_demand: [],
        avg_link_demand: 0,
        avg_link_util: 0,
        mcast_write_link_util: 0,
        noc: {},
    },
};

afterEach(() => {
    h.instanceId = 'test-instance';
    vi.clearAllMocks();
});

describe('useNpeSummary / useNpeWindow fetch-boundary validation', () => {
    it('resolves a well-shaped summary body', async () => {
        mockedGet.mockResolvedValue({ data: validSummary });
        const { result } = renderHook(() => useNpeSummary('trace.json', NpeTraceOrigin.UPLOAD), {
            wrapper: makeWrapper(),
        });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        expect(result.current.data?.n_timesteps).toBe(validSummary.n_timesteps);
    });

    it('rejects a length-mismatched summary as a synthetic 422 AxiosError', async () => {
        const bad = { ...validSummary, timesteps: { ...validSummary.timesteps, active_count: [0] } };
        mockedGet.mockResolvedValue({ data: bad });
        const { result } = renderHook(() => useNpeSummary('trace.json', NpeTraceOrigin.UPLOAD), {
            wrapper: makeWrapper(),
        });
        await waitFor(() => expect(result.current.isError).toBe(true));
        expect(result.current.error?.code).toBe(AxiosError.ERR_BAD_RESPONSE);
        expect(result.current.error?.status).toBe(HttpStatusCode.UnprocessableEntity);
        expect(result.current.error?.response?.data).toEqual({ kind: NpeClientErrorKind.SHAPE });
        expect(result.current.error?.message).toMatch(/active_count/);
    });

    it('rejects a summary without the fabric-event flag as a synthetic 422 AxiosError', async () => {
        // A backend older than this page would serve this; the view must not fall back to deciding the event
        // filter per window (#2356).
        const { has_fabric_events: _omitted, ...bad } = validSummary;
        mockedGet.mockResolvedValue({ data: bad });
        const { result } = renderHook(() => useNpeSummary('trace.json', NpeTraceOrigin.UPLOAD), {
            wrapper: makeWrapper(),
        });
        await waitFor(() => expect(result.current.isError).toBe(true));
        expect(result.current.error?.code).toBe(AxiosError.ERR_BAD_RESPONSE);
        expect(result.current.error?.status).toBe(HttpStatusCode.UnprocessableEntity);
        expect(result.current.error?.response?.data).toEqual({ kind: NpeClientErrorKind.SHAPE });
        expect(result.current.error?.message).toMatch(/fabric-event flag/);
    });

    it('resolves a well-shaped window body', async () => {
        mockedGet.mockResolvedValue({ data: validWindow });
        const { result } = renderHook(() => useNpeWindow('trace.json', NpeTraceOrigin.UPLOAD, 1), {
            wrapper: makeWrapper(),
        });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        expect(result.current.data?.t).toBe(1);
    });

    it("gives a window's link demand as the server converted it (#2826)", async () => {
        const timestep = { ...validWindow.timestep, link_demand: [[0, 1, 1, NoCID.NOC0_EAST, 100]] };
        mockedGet.mockResolvedValue({ data: { ...validWindow, timestep } });
        const { result } = renderHook(() => useNpeWindow('trace.json', NpeTraceOrigin.UPLOAD, 1), {
            wrapper: makeWrapper(),
        });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        expect(result.current.data?.timestep.link_demand).toEqual([[0, 1, 1, NoCID.NOC0_EAST, 100]]);
    });

    it('rejects a malformed window as a synthetic 422 AxiosError', async () => {
        const bad = { ...validWindow, timestep: { ...validWindow.timestep, link_demand: 'nope' } };
        mockedGet.mockResolvedValue({ data: bad });
        const { result } = renderHook(() => useNpeWindow('trace.json', NpeTraceOrigin.UPLOAD, 1), {
            wrapper: makeWrapper(),
        });
        await waitFor(() => expect(result.current.isError).toBe(true));
        expect(result.current.error?.code).toBe(AxiosError.ERR_BAD_RESPONSE);
        expect(result.current.error?.status).toBe(HttpStatusCode.UnprocessableEntity);
        expect(result.current.error?.response?.data).toEqual({ kind: NpeClientErrorKind.SHAPE });
        expect(result.current.error?.message).toMatch(/link_demand array/);
    });

    it('threads the AbortSignal from React Query into axios', async () => {
        mockedGet.mockResolvedValue({ data: validWindow });
        renderHook(() => useNpeWindow('trace.json', NpeTraceOrigin.UPLOAD, 1), { wrapper: makeWrapper() });
        await waitFor(() => expect(mockedGet).toHaveBeenCalled());
        const config = mockedGet.mock.calls[0][1] as { signal?: AbortSignal };
        expect(config.signal).toBeInstanceOf(AbortSignal);
    });
});

describe('useNpeSummary / useNpeWindow trace origin (#2461)', () => {
    const renderWithReport = (client: QueryClient, store = createStore()) => {
        store.set(performanceReportLocationAtom, ReportLocation.LOCAL);
        store.set(activePerformanceReportAtom, { path: 'run-a', reportName: 'run-a' });
        const wrapper = ({ children }: { children: React.ReactNode }) => (
            <Provider store={store}>
                <QueryClientProvider client={client}>{children}</QueryClientProvider>
            </Provider>
        );
        return { store, wrapper };
    };

    const queryKeys = (client: QueryClient) =>
        client
            .getQueryCache()
            .getAll()
            .map((query) => query.queryKey);

    it("names a performance report's trace to both routes and keys it by the report", async () => {
        mockedGet.mockImplementation((url) =>
            Promise.resolve({ data: url === Endpoints.NPE_SUMMARY ? validSummary : validWindow }),
        );
        const client = makeClient();
        const { wrapper } = renderWithReport(client);

        const summary = renderHook(() => useNpeSummary('_ID7.npeviz.zst', NpeTraceOrigin.PERFORMANCE_REPORT), {
            wrapper,
        });
        const window = renderHook(() => useNpeWindow('_ID7.npeviz.zst', NpeTraceOrigin.PERFORMANCE_REPORT, 3), {
            wrapper,
        });
        await waitFor(() => expect(summary.result.current.isSuccess).toBe(true));
        await waitFor(() => expect(window.result.current.isSuccess).toBe(true));

        expect(mockedGet).toHaveBeenCalledWith(
            Endpoints.NPE_SUMMARY,
            expect.objectContaining({ params: { filename: '_ID7.npeviz.zst' } }),
        );
        expect(mockedGet).toHaveBeenCalledWith(
            Endpoints.NPE_WINDOW,
            expect.objectContaining({ params: { filename: '_ID7.npeviz.zst', t: 3 } }),
        );
        expect(queryKeys(client)).toEqual([
            [NPE_PERFORMANCE_SUMMARY_QUERY_KEY, 'test-instance', ReportLocation.LOCAL, 'run-a', '_ID7.npeviz.zst'],
            [NPE_PERFORMANCE_WINDOW_QUERY_KEY, 'test-instance', ReportLocation.LOCAL, 'run-a', '_ID7.npeviz.zst', 3],
        ]);
    });

    it("reads another performance report's trace of the same name afresh", async () => {
        mockedGet.mockResolvedValue({ data: validSummary });
        const client = makeClient();
        const { store, wrapper } = renderWithReport(client);

        const { result } = renderHook(() => useNpeSummary('_ID7.npeviz.zst', NpeTraceOrigin.PERFORMANCE_REPORT), {
            wrapper,
        });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        store.set(activePerformanceReportAtom, { path: 'run-b', reportName: 'run-b' });

        await waitFor(() => expect(mockedGet).toHaveBeenCalledTimes(2));
    });

    it('keeps an uploaded trace on its own keys, without a filename', async () => {
        mockedGet.mockImplementation((url) =>
            Promise.resolve({ data: url === Endpoints.NPE_SUMMARY ? validSummary : validWindow }),
        );
        const client = makeClient();
        const { wrapper } = renderWithReport(client);

        const summary = renderHook(() => useNpeSummary('trace.json', NpeTraceOrigin.UPLOAD), { wrapper });
        const window = renderHook(() => useNpeWindow('trace.json', NpeTraceOrigin.UPLOAD, 1), { wrapper });
        await waitFor(() => expect(summary.result.current.isSuccess).toBe(true));
        await waitFor(() => expect(window.result.current.isSuccess).toBe(true));

        expect(mockedGet).toHaveBeenCalledWith(Endpoints.NPE_SUMMARY, expect.objectContaining({ params: {} }));
        expect(mockedGet).toHaveBeenCalledWith(Endpoints.NPE_WINDOW, expect.objectContaining({ params: { t: 1 } }));
        expect(queryKeys(client)).toEqual([
            [NPE_SUMMARY_QUERY_KEY, 'test-instance', 'trace.json'],
            [NPE_WINDOW_QUERY_KEY, 'test-instance', 'trace.json', 1],
        ]);
    });
});

describe('useNpe / useNPETimelineFile whole-file text fetch', () => {
    it('fetches NPE as text with forcedJSONParsing disabled', async () => {
        mockedGet.mockResolvedValue({ data: JSON.stringify(minimalValidNpeData) });
        const { result } = renderHook(() => useNpe('trace.json'), { wrapper: makeWrapper() });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        expect(mockedGet).toHaveBeenCalledWith(
            Endpoints.NPE,
            expect.objectContaining({
                responseType: 'text',
                transitional: { forcedJSONParsing: false },
                signal: expect.any(AbortSignal),
            }),
        );
        expect(result.current.data?.common_info.version).toBe('1.0.0');
    });

    it('maps an empty body to HTTP 422 on useNpe', async () => {
        mockedGet.mockResolvedValue({ data: null });
        const { result } = renderHook(() => useNpe('trace.json'), { wrapper: makeWrapper() });
        await waitFor(() => expect(result.current.isError).toBe(true));
        expect(result.current.error?.status).toBe(HttpStatusCode.UnprocessableEntity);
        expect(result.current.error?.code).toBe(AxiosError.ERR_BAD_RESPONSE);
        expect(result.current.error?.response?.data).toEqual({ kind: NpeClientErrorKind.PARSE });
    });

    it('maps a malformed JSON string body to HTTP 422 on useNpe', async () => {
        mockedGet.mockResolvedValue({ data: '{not-json' });
        const { result } = renderHook(() => useNpe('trace.json'), { wrapper: makeWrapper() });
        await waitFor(() => expect(result.current.isError).toBe(true));
        expect(result.current.error?.status).toBe(HttpStatusCode.UnprocessableEntity);
        expect(result.current.error?.code).toBe(AxiosError.ERR_BAD_RESPONSE);
        expect(result.current.error?.response?.data).toEqual({ kind: NpeClientErrorKind.PARSE });
    });

    it('fetches timeline with filename param and the same text options', async () => {
        mockedGet.mockResolvedValue({ data: JSON.stringify(minimalValidNpeData) });
        const { result } = renderHook(() => useNPETimelineFile('saved.json'), { wrapper: makeWrapper() });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        expect(mockedGet).toHaveBeenCalledWith(
            `${Endpoints.PERFORMANCE}/npe/timeline`,
            expect.objectContaining({
                responseType: 'text',
                params: { filename: 'saved.json' },
                signal: expect.any(AbortSignal),
            }),
        );
    });

    it('includes instanceId in the useNpe query key', async () => {
        mockedGet.mockResolvedValue({ data: JSON.stringify(minimalValidNpeData) });
        h.instanceId = 'instance-a';
        const client = makeClient();
        const { result } = renderHook(() => useNpe('trace.json'), { wrapper: makeWrapper(client) });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        expect(
            client
                .getQueryCache()
                .getAll()
                .map((query) => query.queryKey),
        ).toEqual([[NPE_QUERY_KEY, 'instance-a', 'trace.json']]);
    });

    it('includes instanceId in the timeline query key', async () => {
        mockedGet.mockResolvedValue({ data: JSON.stringify(minimalValidNpeData) });
        h.instanceId = 'instance-b';
        const client = makeClient();
        const { result } = renderHook(() => useNPETimelineFile('saved.json'), {
            wrapper: makeWrapper(client),
        });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        expect(
            client
                .getQueryCache()
                .getAll()
                .map((query) => query.queryKey),
        ).toEqual([[NPE_TIMELINE_QUERY_KEY, 'instance-b', null, undefined, 'saved.json']]);
    });

    // The server reads a saved trace from the active performance report's folder (#2458).
    it("reads another performance report's trace of the same name afresh", async () => {
        h.instanceId = 'instance-a';
        mockedGet.mockResolvedValueOnce({ data: JSON.stringify({ ...minimalValidNpeData, run: 'a' }) });
        mockedGet.mockResolvedValueOnce({ data: JSON.stringify({ ...minimalValidNpeData, run: 'b' }) });
        const client = makeClient();
        const store = createStore();
        store.set(performanceReportLocationAtom, ReportLocation.LOCAL);
        store.set(activePerformanceReportAtom, { path: 'run-a', reportName: 'run-a' });
        const wrapper = ({ children }: { children: React.ReactNode }) => (
            <Provider store={store}>
                <QueryClientProvider client={client}>{children}</QueryClientProvider>
            </Provider>
        );

        const { result } = renderHook(() => useNPETimelineFile('saved.json'), { wrapper });
        await waitFor(() => expect(result.current.data).toMatchObject({ run: 'a' }));

        store.set(activePerformanceReportAtom, { path: 'run-b', reportName: 'run-b' });

        await waitFor(() => expect(result.current.data).toMatchObject({ run: 'b' }));
        expect(mockedGet).toHaveBeenCalledTimes(2);
    });

    it('does not reuse the useNpe cache across instanceIds for the same basename', async () => {
        mockedGet.mockResolvedValue({ data: JSON.stringify(minimalValidNpeData) });
        const client = makeClient();
        const wrapper = makeWrapper(client);

        h.instanceId = 'instance-a';
        const first = renderHook(() => useNpe('trace.json'), { wrapper });
        await waitFor(() => expect(first.result.current.isSuccess).toBe(true));
        first.unmount();

        expect(client.getQueryData([NPE_QUERY_KEY, 'instance-a', 'trace.json'])).toEqual(minimalValidNpeData);
        expect(client.getQueryData([NPE_QUERY_KEY, 'instance-b', 'trace.json'])).toBeUndefined();

        mockedGet.mockClear();
        mockedGet.mockResolvedValue({ data: JSON.stringify(minimalValidNpeData) });
        h.instanceId = 'instance-b';
        const second = renderHook(() => useNpe('trace.json'), { wrapper });
        await waitFor(() => expect(second.result.current.isSuccess).toBe(true));
        expect(mockedGet).toHaveBeenCalledTimes(1);
        expect(client.getQueryData([NPE_QUERY_KEY, 'instance-b', 'trace.json'])).toEqual(minimalValidNpeData);
    });

    it.each([
        ['useNpe', () => useNpe('trace.json')],
        ['useNPETimelineFile', () => useNPETimelineFile('saved.json')],
    ])('%s gives link demand as a percentage, converted once (#2826)', async (_, useTrace) => {
        // No maximum of its own: a trace that gives one reads the same however often it is converted.
        const trace = {
            ...minimalValidNpeData,
            common_info: { ...minimalValidNpeData.common_info, arch: DeviceArchitecture.WORMHOLE },
            timestep_data: [{ active_transfers: [], link_demand: [[0, 1, 1, NoCID.NOC0_EAST, 45]] }],
        };
        mockedGet.mockResolvedValue({ data: JSON.stringify(trace) });
        const { result } = renderHook(useTrace, { wrapper: makeWrapper() });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        expect(result.current.data?.timestep_data[0].link_demand).toEqual([[0, 1, 1, NoCID.NOC0_EAST, 150]]);
    });

    it('aborts the prior in-flight fetch when a second fetchNpeText starts', async () => {
        let resolveFirst: ((value: { data: string }) => void) | undefined;
        mockedGet.mockImplementationOnce((_url, config) => {
            return new Promise((resolve, reject) => {
                resolveFirst = resolve;
                const signal = config?.signal as AbortSignal | undefined;
                signal?.addEventListener('abort', () => {
                    reject(new DOMException('Aborted', 'AbortError'));
                });
            });
        });
        mockedGet.mockResolvedValueOnce({ data: JSON.stringify(minimalValidNpeData) });

        const first = fetchNpeText(Endpoints.NPE);
        const second = fetchNpeText(Endpoints.NPE);
        await expect(second).resolves.toEqual(minimalValidNpeData);
        await expect(first).rejects.toThrow();
        // Keep the first promise from hanging if abort listener never fired in the mock.
        resolveFirst?.({ data: JSON.stringify(minimalValidNpeData) });
    });
});
