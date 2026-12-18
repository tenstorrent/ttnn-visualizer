// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Every memory report hook caches under the active report's path and checks each answer
 * against the report's own id (#2375). The two are derived separately in each hook, and a
 * freshly picked remote report is where they differ: its path is the remote path, while
 * the server names it by the folder it synced to. A hook that compared the path's basename,
 * or skipped the check, would cache another report's answer or refuse its own.
 *
 * `useGetClusterTopology` has its own spec, remote case included, since it reads rank by rank.
 */

import { cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider, QueryKey } from '@tanstack/react-query';
import { Provider, createStore } from 'jotai';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
    useAllocationFailureDetails,
    useBufferChunks,
    useBuffers,
    useCircularBufferAllocations,
    useDevices,
    useDramFallbackMap,
    useGetClusterDescription,
    useGetL1BankCount,
    useGetL1SmallMarker,
    useL1Peak,
    useOperationBuffers,
    useOperationDetailQuery,
    useOperationDetails,
    useOperationRecords,
    useOperationSummaries,
    useOperationsList,
    useReportErrors,
    useReportMetadata,
    useReportSourceFiles,
    useTensors,
} from '../src/hooks/useAPI';
import {
    ALLOCATION_FAILURES_QUERY_KEY,
    CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
    DRAM_FALLBACKS_QUERY_KEY,
    L1_PEAK_QUERY_KEY,
    OPERATIONS_QUERY_KEY,
    OPERATION_RECORDS_QUERY_KEY,
    OPERATION_SUMMARIES_QUERY_KEY,
    REPORT_METADATA_QUERY_KEY,
} from '../src/definitions/ReportQueryKeys';
import { activeProfilerReportAtom } from '../src/store/app';
import axiosInstance from '../src/libs/axiosInstance';
import Endpoints from '../src/definitions/Endpoints';
import { ACTIVE_MEMORY_REPORT_HEADER } from '../src/definitions/ReportHeaders';
import { isReportChangedError } from '../src/functions/memoryReportRequest';
import { BufferType } from '../src/model/BufferType';
import { L1PeakResponse } from '../src/model/L1PeakDecomposition';

vi.mock('../src/libs/axiosInstance', () => ({
    default: {
        get: vi.fn(),
    },
    getOrCreateInstanceId: () => 'test-instance',
}));

vi.mock('../src/functions/createToastNotification', () => ({ default: vi.fn() }));

// Freshly picked: `path` is the remote path, and its basename is not the synced folder's name
const REMOTE_REPORT = { path: '/remote/profiler/reports/bert ', reportName: 'bert', syncedName: 'bert' };
const OPERATION_ID = 1;

// Enough of each endpoint's body for its fetcher to finish; the rest answer an empty list
const BODIES: Record<string, unknown> = {
    [`${Endpoints.OPERATIONS_LIST}/${OPERATION_ID}`]: {
        id: OPERATION_ID,
        stack_trace: '',
        device_operations: [],
        inputs: [],
        outputs: [],
        buffers: [],
    },
    [`${Endpoints.OPERATION_BUFFERS}/${OPERATION_ID}`]: { id: OPERATION_ID, buffers: [] },
    [Endpoints.OPERATION_SUMMARIES]: { operations: [], next_cursor: null, has_more: false, total_count: 0 },
    [Endpoints.OPERATION_RECORDS]: { operations: [], next_cursor: null, has_more: false, total_count: 0 },
    [Endpoints.REPORT_METADATA]: {},
    [Endpoints.DEVICES]: [{ device_id: 0 }],
    [Endpoints.ALLOCATION_FAILURES]: [],
    [Endpoints.DRAM_FALLBACKS]: [],
    [Endpoints.L1_PEAK]: {
        operations: [],
        top: [],
        peak: null,
        capacity_bytes: null,
        exceeds_capacity: false,
        reconciled_away_count: 0,
        unattributable_stale_address_count: 0,
        device_count: 1,
    },
    [Endpoints.CLUSTER_DESCRIPTOR]: { chips: {} },
    [Endpoints.MESH_DESCRIPTOR]: { chips: {} },
};

const answerAs = (reportId: string) =>
    vi.mocked(axiosInstance.get).mockImplementation((url) =>
        Promise.resolve({
            data: BODIES[String(url)] ?? [],
            headers: { [ACTIVE_MEMORY_REPORT_HEADER]: reportId },
        }),
    );

const HOOKS: [string, () => unknown, QueryKey][] = [
    [
        'useGetL1SmallMarker',
        () => useGetL1SmallMarker(),
        ['fetch-all-buffers', BufferType.L1_SMALL, REMOTE_REPORT.path],
    ],
    [
        'useOperationBuffers',
        () => useOperationBuffers(OPERATION_ID),
        ['get-operation-buffers', OPERATION_ID, REMOTE_REPORT.path],
    ],
    ['useGetClusterDescription', () => useGetClusterDescription(), ['get-cluster-description', REMOTE_REPORT.path]],
    ['useOperationsList', () => useOperationsList(), [OPERATIONS_QUERY_KEY, REMOTE_REPORT.path]],
    ['useOperationSummaries', () => useOperationSummaries(), [OPERATION_SUMMARIES_QUERY_KEY, REMOTE_REPORT.path]],
    ['useOperationRecords', () => useOperationRecords(), [OPERATION_RECORDS_QUERY_KEY, REMOTE_REPORT.path]],
    ['useReportErrors', () => useReportErrors(), ['get-report-errors', REMOTE_REPORT.path]],
    [
        'useOperationDetails',
        () => useOperationDetails(OPERATION_ID),
        ['get-operation-detail', OPERATION_ID, REMOTE_REPORT.path],
    ],
    [
        'useOperationDetailQuery',
        () => useOperationDetailQuery(OPERATION_ID),
        ['get-operation-detail', OPERATION_ID, REMOTE_REPORT.path],
    ],
    [
        'useAllocationFailureDetails',
        () => useAllocationFailureDetails(true),
        [ALLOCATION_FAILURES_QUERY_KEY, REMOTE_REPORT.path],
    ],
    ['useDramFallbackMap', () => useDramFallbackMap(true), [DRAM_FALLBACKS_QUERY_KEY, REMOTE_REPORT.path]],
    ['useL1Peak', () => useL1Peak(), [L1_PEAK_QUERY_KEY, REMOTE_REPORT.path]],
    [
        'useCircularBufferAllocations',
        () => useCircularBufferAllocations(),
        [CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY, REMOTE_REPORT.path],
    ],
    ['useReportMetadata', () => useReportMetadata(), [REPORT_METADATA_QUERY_KEY, REMOTE_REPORT.path]],
    ['useReportSourceFiles', () => useReportSourceFiles(), ['get-report-source-files', REMOTE_REPORT.path]],
    [
        'useBufferChunks',
        () => useBufferChunks(OPERATION_ID, 0, BufferType.L1),
        ['get-buffer-chunks', OPERATION_ID, 0, BufferType.L1, REMOTE_REPORT.path],
    ],
    ['useTensors', () => useTensors(), ['get-tensors', REMOTE_REPORT.path, 'all']],
    ['useDevices', () => useDevices(), ['get-devices', REMOTE_REPORT.path]],
    ['useBuffers', () => useBuffers(BufferType.L1), ['fetch-buffers-by-operation', BufferType.L1, REMOTE_REPORT.path]],
];

const renderForRemoteReport = (useHook: () => unknown) => {
    const store = createStore();
    store.set(activeProfilerReportAtom, REMOTE_REPORT);
    const queryClient = new QueryClient();

    renderHook(useHook, {
        wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        ),
    });

    return queryClient;
};

beforeEach(() => {
    vi.mocked(axiosInstance.get).mockReset();
});

afterEach(cleanup);

describe.each(HOOKS)('%s for a freshly picked remote report (#2375)', (_name, useHook, queryKey) => {
    it('caches an answer naming its synced folder', async () => {
        answerAs(REMOTE_REPORT.syncedName);
        const queryClient = renderForRemoteReport(useHook);

        await waitFor(() => expect(queryClient.getQueryState(queryKey)?.status).toBe('success'));
    });

    it('throws away an answer naming the basename of its remote path', async () => {
        answerAs('bert ');
        const queryClient = renderForRemoteReport(useHook);

        await waitFor(() => expect(queryClient.getQueryState(queryKey)?.status).toBe('error'));
        expect(isReportChangedError(queryClient.getQueryState(queryKey)?.error)).toBe(true);
        expect(queryClient.getQueryData(queryKey)).toBeUndefined();
    });
});

// Read whole until #1574: the app reads one page, so a first page must not pass for the report
describe('useOperationSummaries given a paged answer', () => {
    it('refuses it rather than reading the first page as every operation', async () => {
        vi.mocked(axiosInstance.get).mockResolvedValue({
            data: { operations: [], next_cursor: 'next', has_more: true, total_count: 10 },
            headers: { [ACTIVE_MEMORY_REPORT_HEADER]: REMOTE_REPORT.syncedName },
        });
        const queryClient = renderForRemoteReport(() => useOperationSummaries());
        const queryKey = [OPERATION_SUMMARIES_QUERY_KEY, REMOTE_REPORT.path];

        await waitFor(() => expect(queryClient.getQueryState(queryKey)?.status).toBe('error'));
        expect(queryClient.getQueryData(queryKey)).toBeUndefined();
    });
});

// The route sends the agent's snake_case, null for a non-finite figure; the tab reads camelCase and NaN.
describe('useL1Peak', () => {
    it('caches the answer as the app reads it', async () => {
        vi.mocked(axiosInstance.get).mockResolvedValue({
            data: {
                ...(BODIES[Endpoints.L1_PEAK] as object),
                operations: [
                    {
                        operation_id: 7,
                        total_bytes: null,
                        circular_buffer_bytes: 0,
                        intermediate_tensor_bytes: 0,
                        persistent_tensor_bytes: 0,
                        stale_tensor_bytes: 0,
                        precision: 'exact',
                        reconciled_away_count: 0,
                    },
                ],
                device_count: 2,
            },
            headers: { [ACTIVE_MEMORY_REPORT_HEADER]: REMOTE_REPORT.syncedName },
        });
        const queryClient = renderForRemoteReport(() => useL1Peak());
        const queryKey = [L1_PEAK_QUERY_KEY, REMOTE_REPORT.path];

        await waitFor(() => expect(queryClient.getQueryState(queryKey)?.status).toBe('success'));
        const data = queryClient.getQueryData<L1PeakResponse>(queryKey)!;
        expect(data.operations[0].operationId).toBe(7);
        expect(data.operations[0].totalBytes).toBeNaN();
        expect(data.deviceCount).toBe(2);
    });

    // The server replays every graph per request and keeps no cache, so a remount must not ask again.
    it('serves a remount from the cache rather than replaying again', async () => {
        answerAs(REMOTE_REPORT.syncedName);
        const store = createStore();
        store.set(activeProfilerReportAtom, REMOTE_REPORT);
        const queryClient = new QueryClient();
        const wrapper = ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        );
        const l1PeakRequests = () =>
            vi.mocked(axiosInstance.get).mock.calls.filter(([url]) => url === Endpoints.L1_PEAK).length;

        const first = renderHook(() => useL1Peak(), { wrapper });
        await waitFor(() => expect(first.result.current.isSuccess).toBe(true));
        first.unmount();
        const second = renderHook(() => useL1Peak(), { wrapper });

        expect(second.result.current.isSuccess).toBe(true);
        expect(second.result.current.isFetching).toBe(false);
        expect(l1PeakRequests()).toBe(1);
    });
});

describe('useGetL1BankCount', () => {
    const DEVICES_QUERY_KEY = ['get-devices', REMOTE_REPORT.path];

    const renderBankCount = (devices: unknown[]) => {
        vi.mocked(axiosInstance.get).mockImplementation((url) =>
            Promise.resolve({
                data: url === Endpoints.DEVICES ? devices : [],
                headers: { [ACTIVE_MEMORY_REPORT_HEADER]: REMOTE_REPORT.syncedName },
            }),
        );
        const store = createStore();
        store.set(activeProfilerReportAtom, REMOTE_REPORT);
        const queryClient = new QueryClient();
        const { result } = renderHook(() => useGetL1BankCount(), {
            wrapper: ({ children }: { children: ReactNode }) => (
                <QueryClientProvider client={queryClient}>
                    <Provider store={store}>{children}</Provider>
                </QueryClientProvider>
            ),
        });

        return { result, queryClient };
    };

    it("reads the first device's l1_num_banks", async () => {
        const { result } = renderBankCount([
            { device_id: 0, l1_num_banks: 120 },
            { device_id: 1, l1_num_banks: 64 },
        ]);

        await waitFor(() => expect(result.current).toBe(120));
    });

    // The even split then takes L1_NUM_CORES.
    it.each([
        ['no devices', []],
        ['a device without one', [{ device_id: 0 }]],
        ['a device recording 0', [{ device_id: 0, l1_num_banks: 0 }]],
        ['a device recording a negative count', [{ device_id: 0, l1_num_banks: -4 }]],
        ['a device recording a fraction', [{ device_id: 0, l1_num_banks: 1.5 }]],
    ])('gives no bank count for %s', async (_label, devices) => {
        const { result, queryClient } = renderBankCount(devices);

        await waitFor(() => expect(queryClient.getQueryState(DEVICES_QUERY_KEY)?.status).toBe('success'));
        expect(result.current).toBeUndefined();
    });
});
