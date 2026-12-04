// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Whether two reports come from the same run is a property of the reports, so
 * the fetch that decides it must not follow the performance tab's view filters
 * (#1812). Merge devices in particular returns roughly one row per device, which
 * the positional match can never line up against the memory report.
 */

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider, useIsFetching } from '@tanstack/react-query';
import { Provider, createStore, useAtomValue } from 'jotai';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
    useGetDeviceOperationListPerf,
    useGetDeviceOperationListPerfByOpId,
    useLinkedPerformanceReport,
    useOpToPerfIdFiltered,
    useOpToPerfIdForPerfTable,
    useOperationsList,
    usePerformanceReport,
} from '../src/hooks/useAPI';
import {
    activePerformanceReportAtom,
    activePerformanceReportFolderNameAtom,
    activeProfilerReportAtom,
    filterBySignpostAtom,
    hideHostOpsAtom,
    mergeDevicesAtom,
    stackedGroupByAtom,
    tracingModeAtom,
} from '../src/store/app';
import { StackedGroupBy } from '../src/definitions/StackedPerfTable';
import { OpType } from '../src/definitions/Performance';
import { useAllocationFailures } from '../src/hooks/useAllocationFailures';
import { AtomProvider, type AtomProviderInitialValues } from './helpers/atomProvider';
import axiosInstance from '../src/libs/axiosInstance';
import { toAllocationFailuresBody } from './helpers/failureResponses';
import { Operation } from '../src/model/APIData';
import Endpoints from '../src/definitions/Endpoints';
import type { PerfTableRow } from '../src/model/PerfTable';
import { toOperationSummariesResponse } from './helpers/operationSummaries';

vi.mock('../src/libs/axiosInstance', () => ({
    default: {
        get: vi.fn(),
    },
    // Fixed so the report keys below stay stable across cases; instance scoping
    // itself is covered in `performanceReportQueryKey.spec.ts`.
    getOrCreateInstanceId: () => 'test-instance',
}));

const REPORT_NAME = '2026_08_14_10_00_00';
const ACTIVE_REPORT = { path: REPORT_NAME, reportName: REPORT_NAME };
const SIGNPOST = { id: 42, op_code: 'BEGIN_TRACE' };
const END_SIGNPOST = { id: 43, op_code: 'END_TRACE' };

/** Every view filter turned away from its default at once. */
const FILTERED_VIEW: AtomProviderInitialValues = [
    [mergeDevicesAtom, false],
    [hideHostOpsAtom, false],
    [tracingModeAtom, true],
    [filterBySignpostAtom, [SIGNPOST, null]],
];

interface RequestParams {
    name: string;
    hide_host_ops: boolean;
    merge_devices: boolean;
    tracing_mode: boolean;
    group_by: StackedGroupBy;
    start_signpost?: string;
    end_signpost?: string;
}

const getReportRequests = (): RequestParams[] =>
    vi
        .mocked(axiosInstance.get)
        .mock.calls.filter(([url]) => String(url).includes(Endpoints.PERFORMANCE_RESULTS_REPORT))
        .map(([, config]) => (config as { params: RequestParams }).params);

const useBothReports = () => {
    const name = useAtomValue(activePerformanceReportFolderNameAtom);

    return [usePerformanceReport(name), useLinkedPerformanceReport()];
};

// A fresh client per test: `staleTime: Infinity` would otherwise let one test's
// cached report answer the next test's request, hiding a refetch.
const renderWithView = <T,>(hook: () => T, view: AtomProviderInitialValues = []) => {
    const queryClient = new QueryClient();

    return renderHook(hook, {
        wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <AtomProvider initialValues={[[activePerformanceReportAtom, ACTIVE_REPORT], ...view]}>
                    {children}
                </AtomProvider>
            </QueryClientProvider>
        ),
    });
};

/** The same wiring against a live store, so a view filter can be changed mid-test. */
const renderWithStore = <T,>(hook: () => T, store: ReturnType<typeof createStore>) => {
    const queryClient = new QueryClient();

    store.set(activePerformanceReportAtom, ACTIVE_REPORT);

    return renderHook(hook, {
        wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        ),
    });
};

beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(axiosInstance.get).mockResolvedValue({ data: { report: [], stacked_report: [], signposts: [] } });
});

// RTL auto-cleanup is off in this project, and these cases assert exact request
// counts — a tree left mounted keeps its query subscriptions alive and can fire a
// refetch into the next test's tally.
afterEach(cleanup);

describe('useLinkedPerformanceReport', () => {
    it('asks for the whole run with devices merged and host ops hidden, whatever the tab is showing', async () => {
        renderWithView(() => useLinkedPerformanceReport(), FILTERED_VIEW);

        await waitFor(() => expect(getReportRequests()).toHaveLength(1));

        expect(getReportRequests()[0]).toMatchObject({
            name: REPORT_NAME,
            merge_devices: true,
            hide_host_ops: true,
            tracing_mode: false,
        });
        expect(getReportRequests()[0].start_signpost).toBeUndefined();
        expect(getReportRequests()[0].end_signpost).toBeUndefined();
    });

    // The last filter #1812 named to be pinned. Since tt-perf-report 1.5.0 a merged
    // report keeps its host-time sort, so the toggle changes the row sequence link
    // resolution sees; see the tracingMode note in CONVENTIONS.md.
    it('pins tracing mode off, whatever the tab is showing', async () => {
        renderWithView(() => useLinkedPerformanceReport(), [[tracingModeAtom, true]]);

        await waitFor(() => expect(getReportRequests()).toHaveLength(1));

        expect(getReportRequests()[0].tracing_mode).toBe(false);
    });

    // `fetchPerformanceReport` takes its params as one object precisely so two of
    // these adjacent booleans cannot be swapped without a type error. Nothing
    // enforced the object -> query-string mapping itself, though, and every other
    // case here happens to hold the three at the same value, so a swap stayed
    // invisible. Assert the whole params object with all three distinct.
    it('sends every filter under its own request parameter', async () => {
        renderWithView(
            () => usePerformanceReport(REPORT_NAME),
            [
                [mergeDevicesAtom, false],
                [hideHostOpsAtom, true],
                [tracingModeAtom, true],
                [stackedGroupByAtom, StackedGroupBy.MEMORY],
                [filterBySignpostAtom, [SIGNPOST, END_SIGNPOST]],
            ],
        );

        await waitFor(() => expect(getReportRequests()).toHaveLength(1));

        expect(getReportRequests()[0]).toEqual({
            name: REPORT_NAME,
            merge_devices: false,
            hide_host_ops: true,
            tracing_mode: true,
            group_by: StackedGroupBy.MEMORY,
            start_signpost: SIGNPOST.op_code,
            end_signpost: END_SIGNPOST.op_code,
        });
    });

    it('shares the performance tab request while the tab is at its defaults', async () => {
        renderWithView(useBothReports);

        await waitFor(() => expect(getReportRequests().length).toBeGreaterThan(0));

        expect(getReportRequests()).toHaveLength(1);
    });

    it('keeps the report it has when the tab switches its stacked grouping', async () => {
        // Grouping cannot change `report`, but it is part of the query key, so
        // following it would move the link query to a fresh key — no data, and
        // the badge blanking to PENDING — on a control that reshapes only the
        // stacked chart.
        const store = createStore();
        const { result } = renderWithStore(useBothReports, store);

        await waitFor(() => expect(result.current[1].data).toBeDefined());

        act(() => store.set(stackedGroupByAtom, StackedGroupBy.MEMORY));

        expect(result.current[1].data).toBeDefined();
        expect(result.current[1].isFetching).toBe(false);

        await waitFor(() => expect(getReportRequests().at(-1)?.group_by).toBe(StackedGroupBy.MEMORY));
    });

    it('makes no request when the tab switches between Operation and Source line', async () => {
        // Source line is rolled up from the operation-grouped report in the browser, so
        // tt-perf-report is never asked for it and the switch reuses the cached report.
        const store = createStore();
        const { result } = renderWithStore(useBothReports, store);

        await waitFor(() => expect(result.current[0].data).toBeDefined());
        const requestCount = getReportRequests().length;

        act(() => store.set(stackedGroupByAtom, StackedGroupBy.SOURCE_LINE));

        expect(result.current[0].data).toBeDefined();
        expect(result.current[0].isFetching).toBe(false);
        expect(getReportRequests()).toHaveLength(requestCount);
        expect(getReportRequests().every((request) => request.group_by === StackedGroupBy.OP)).toBe(true);
    });

    it('fetches separately once a view filter is applied, leaving the tab request filtered', async () => {
        renderWithView(useBothReports, FILTERED_VIEW);

        await waitFor(() => expect(getReportRequests()).toHaveLength(2));

        expect(getReportRequests()).toEqual(
            expect.arrayContaining([
                expect.objectContaining({
                    merge_devices: false,
                    hide_host_ops: false,
                    tracing_mode: true,
                    start_signpost: 'BEGIN_TRACE',
                }),
                expect.objectContaining({ merge_devices: true, hide_host_ops: true, tracing_mode: false }),
            ]),
        );
    });
});

const DEVICE_OP_NAMES = ['Matmul', 'Softmax'];
const NUM_DEVICES = 2;

const perfRow = (id: number, rawOpCode: string, device = 0) => ({
    id: String(id),
    raw_op_code: rawOpCode,
    device: String(device),
    op_type: OpType.DEVICE_OP,
    device_time: '100',
});

/** The same run with devices unmerged: each operation appears once per device. */
const unmergedRows = DEVICE_OP_NAMES.flatMap((name, index) =>
    Array.from({ length: NUM_DEVICES }, (_, device) => perfRow(index * NUM_DEVICES + device + 2, name, device)),
);

/**
 * One row per operation — the shape the memory report's op sequence lines up with.
 *
 * Derived from the unmerged rows rather than renumbered, because tt-perf-report
 * does not renumber either: `ORIGINAL_ROW` is stamped from the source CSV's row
 * index before `merge_device_rows` runs, and merging keeps one constituent row's
 * dict, so a merged id is always one of the unmerged ids. Numbering these `2, 3`
 * against unmerged `2, 3, 4, 5` would invent a second id space in which unmerged
 * row 3 (Matmul on device 1) collides with merged row 3 (Softmax) — a join the
 * real report cannot produce, and a false alarm for whoever reads the fixture next.
 *
 * Each carries the per-device rows it stands for, as the backend reads them from
 * the merge (#2177).
 */
const mergedRows = DEVICE_OP_NAMES.map((_name, index) => ({
    ...unmergedRows[index * NUM_DEVICES]!,
    device_row_ids: unmergedRows.slice(index * NUM_DEVICES, (index + 1) * NUM_DEVICES).map(({ id }) => Number(id)),
}));

const memoryOperations = DEVICE_OP_NAMES.map((name, index) => ({
    id: index + 1,
    name: `ttnn.${name.toLowerCase()}`,
    stack_trace: '',
    inputs: [],
    outputs: [],
    arguments: [],
    // Closed, as every completed launch is: an unclosed start is how older captures record
    // a launch that threw, which the match leaves out.
    device_operations: [
        { node_type: 'function_start', params: { name } },
        { node_type: 'function_end', params: { name } },
    ],
}));

const NESTED_DEVICE_OP_NAMES = ['SparseMatmulDeviceOperation', 'UnaryDeviceOperation'];
const nestedMemoryOperations = [
    {
        id: 59,
        name: 'ttnn.sparse_matmul',
        stack_trace: '',
        inputs: [],
        outputs: [],
        arguments: [],
        device_operations: [
            { id: 10, node_type: 'function_start', params: { name: NESTED_DEVICE_OP_NAMES[0] } },
            { id: 11, node_type: 'function_start', params: { name: NESTED_DEVICE_OP_NAMES[1] } },
            { id: 12, node_type: 'function_end', params: { name: NESTED_DEVICE_OP_NAMES[1] } },
            { id: 13, node_type: 'function_end', params: { name: NESTED_DEVICE_OP_NAMES[0] } },
        ],
    },
];

describe('report matching under a filtered performance tab', () => {
    beforeEach(() => {
        // The endpoint really does return roughly one row per device when merging
        // is off, which is what used to break the positional match (#1812).
        vi.mocked(axiosInstance.get).mockImplementation((url: string, config?: unknown) => {
            if (url.includes(Endpoints.PERFORMANCE_RESULTS_REPORT)) {
                const { params } = config as { params: RequestParams };

                return Promise.resolve({
                    data: {
                        // Copied per response, as a real one would be. Handing back the
                        // same array reference lets the module-level match cache in
                        // `useAPI` serve one case's result to the next, so a case would
                        // assert against a cached match rather than its own.
                        report: [...(params.merge_devices ? mergedRows : unmergedRows)],
                        stacked_report: [],
                        signposts: [],
                    },
                });
            }

            if (url.includes(Endpoints.OPERATIONS_LIST)) {
                return Promise.resolve({ data: [...memoryOperations] });
            }

            if (url.includes(Endpoints.OPERATION_SUMMARIES)) {
                return Promise.resolve({ data: toOperationSummariesResponse(memoryOperations) });
            }

            if (url.includes(Endpoints.DEVICES)) {
                return Promise.resolve({
                    data: Array.from({ length: NUM_DEVICES }, (_, device) => ({ device_id: device })),
                });
            }

            return Promise.resolve({ data: [] });
        });
    });

    it.each([
        ['at its defaults', [] as AtomProviderInitialValues],
        ['with every view filter applied', FILTERED_VIEW],
    ])('matches the memory report to the performance report with the tab %s', async (_label, view) => {
        const { result } = renderWithView(
            () => useGetDeviceOperationListPerf(),
            [[activeProfilerReportAtom, ACTIVE_REPORT], ...view],
        );

        await waitFor(() => expect(result.current).toHaveLength(DEVICE_OP_NAMES.length));

        expect(result.current.map((operation) => operation.perfData?.raw_op_code)).toEqual(DEVICE_OP_NAMES);
    });

    // Keyed on the profiler op id, which is deliberately not the perf row's own id
    // in these fixtures (op 1 matches perf row '2'). Keyed on anything else, every
    // virtualised row would show another operation's perf data, or none.
    it('groups the match by profiler op id, not by the perf row id', async () => {
        const { result } = renderWithView(
            () => useGetDeviceOperationListPerfByOpId(),
            [[activeProfilerReportAtom, ACTIVE_REPORT]],
        );

        await waitFor(() => expect(result.current.size).toBe(DEVICE_OP_NAMES.length));

        expect(result.current.get(1)?.map((operation) => operation.perfData?.raw_op_code)).toEqual(['Matmul']);
        expect(result.current.get(2)?.map((operation) => operation.perfData?.raw_op_code)).toEqual(['Softmax']);
    });

    it('links nested operations in function-end order (#1860)', async () => {
        const functionEndNames = [...NESTED_DEVICE_OP_NAMES].reverse();

        vi.mocked(axiosInstance.get).mockImplementation((url: string) => {
            if (url.includes(Endpoints.PERFORMANCE_RESULTS_REPORT)) {
                return Promise.resolve({
                    data: {
                        report: functionEndNames.map((name, index) => perfRow(index, name)),
                        stacked_report: [],
                        signposts: [],
                    },
                });
            }

            if (url.includes(Endpoints.OPERATIONS_LIST)) {
                return Promise.resolve({ data: [...nestedMemoryOperations] });
            }

            if (url.includes(Endpoints.OPERATION_SUMMARIES)) {
                return Promise.resolve({ data: toOperationSummariesResponse(nestedMemoryOperations) });
            }

            if (url.includes(Endpoints.DEVICES)) {
                return Promise.resolve({ data: [{ device_id: 0 }] });
            }

            return Promise.resolve({ data: [] });
        });

        const { result } = renderWithView(
            () => useGetDeviceOperationListPerf(),
            [[activeProfilerReportAtom, ACTIVE_REPORT]],
        );

        await waitFor(() => expect(result.current).toHaveLength(NESTED_DEVICE_OP_NAMES.length));

        expect(result.current.map(({ name }) => name)).toEqual(functionEndNames);
        expect(result.current.map(({ perfData }) => perfData?.raw_op_code)).toEqual(functionEndNames);
        // Each row keeps the scope it ran in: the inner start closes first.
        expect(result.current.map(({ startNodeId }) => startNodeId)).toEqual([11, 10]);
    });

    it.each([
        ['a node named null', { node_type: 'function_start', params: { name: null } }],
        ['a node named with a number', { node_type: 'function_end', params: { name: 7 } }],
        ['a missing node', null as unknown as object],
    ])('links the whole report past %s in one graph (#2481)', async (_label, badNode) => {
        const operations = memoryOperations.map((operation, index) => {
            const [start, end] = operation.device_operations;

            return index === 0 ? { ...operation, device_operations: [start, badNode, end] } : operation;
        });
        const serveDefault = vi.mocked(axiosInstance.get).getMockImplementation()!;

        vi.mocked(axiosInstance.get).mockImplementation((url, config) =>
            url.includes(Endpoints.OPERATION_SUMMARIES)
                ? Promise.resolve({ data: toOperationSummariesResponse(operations) })
                : serveDefault(url, config),
        );

        const { result } = renderWithView(
            () => useGetDeviceOperationListPerf(),
            [[activeProfilerReportAtom, ACTIVE_REPORT]],
        );

        await waitFor(() => expect(result.current).toHaveLength(DEVICE_OP_NAMES.length));

        expect(result.current.map(({ perfData }) => perfData?.raw_op_code)).toEqual(DEVICE_OP_NAMES);
    });

    describe('a failed launch followed by a same-named retry', () => {
        const OUT_OF_MEMORY =
            'Out of Memory: Not enough space to allocate 3276800 B L1 buffer across 4 banks, where each bank needs to store 819200 B, but bank size is only 1382720 B';

        const closed = (name: string) => [
            { node_type: 'function_start', params: { name } },
            { node_type: 'function_end', params: { name } },
        ];

        // The two shapes tt-metal records a launch that threw in: newer captures close
        // the scope marked aborted, older ones leave it open.
        const FAILED_SHAPES = {
            aborted: [
                { node_type: 'function_start', params: { name: 'Matmul' } },
                { node_type: 'function_end', params: { name: 'Matmul', aborted: 'true' } },
            ],
            unclosed: [{ node_type: 'function_start', params: { name: 'Matmul' } }],
        };

        const operationsWith = (failedGraph: object[]) => [
            {
                id: 1,
                name: 'ttnn.matmul',
                stack_trace: '',
                inputs: [],
                outputs: [],
                arguments: [],
                device_operations: failedGraph,
                // As `to_nested_dict` serialises it: no operation id or name.
                error: {
                    error_type: 'RuntimeError',
                    error_message: OUT_OF_MEMORY,
                    stack_trace: '',
                    timestamp: '',
                    rank: 0,
                },
            },
            ...[
                [2, 'Matmul'],
                [3, 'Softmax'],
            ].map(([id, name]) => ({
                id,
                name: `ttnn.${String(name).toLowerCase()}`,
                stack_trace: '',
                inputs: [],
                outputs: [],
                arguments: [],
                device_operations: closed(String(name)),
                error: null,
            })),
        ];

        const mockRun = (failedGraph: object[], rawOpCodes: string[]) =>
            vi.mocked(axiosInstance.get).mockImplementation((url: string) => {
                if (url.includes(Endpoints.PERFORMANCE_RESULTS_REPORT)) {
                    return Promise.resolve({
                        data: {
                            report: rawOpCodes.map((name, index) => perfRow(index + 10, name)),
                            stacked_report: [],
                            signposts: [],
                        },
                    });
                }

                if (url.includes(Endpoints.OPERATIONS_LIST)) {
                    return Promise.resolve({ data: operationsWith(failedGraph) });
                }

                if (url.includes(Endpoints.OPERATION_SUMMARIES)) {
                    return Promise.resolve({ data: toOperationSummariesResponse(operationsWith(failedGraph)) });
                }

                if (url.includes(Endpoints.ALLOCATION_FAILURES)) {
                    return Promise.resolve({
                        data: toAllocationFailuresBody(operationsWith(failedGraph) as unknown as Operation[]),
                    });
                }

                if (url.includes(Endpoints.DEVICES)) {
                    return Promise.resolve({ data: [{ device_id: 0 }] });
                }

                return Promise.resolve({ data: [] });
            });

        it.each(Object.entries(FAILED_SHAPES))(
            'links the retry, not the failed launch, to the row (%s capture)',
            async (_shape, failedGraph) => {
                mockRun(failedGraph, ['Matmul', 'Softmax']);

                const { result } = renderWithView(
                    () => useGetDeviceOperationListPerfByOpId(),
                    [[activeProfilerReportAtom, ACTIVE_REPORT]],
                );

                await waitFor(() => expect(result.current.size).toBe(2));

                expect(result.current.has(1)).toBe(false);
                expect(result.current.get(2)?.map(({ perfData }) => perfData?.id)).toEqual(['10']);
                expect(result.current.get(3)?.map(({ perfData }) => perfData?.id)).toEqual(['11']);
            },
        );

        it('lists the failure once the reports link', async () => {
            mockRun(FAILED_SHAPES.aborted, ['Matmul', 'Softmax']);

            const { result } = renderWithView(
                () => useAllocationFailures(useOpToPerfIdForPerfTable()),
                [[activeProfilerReportAtom, ACTIVE_REPORT]],
            );

            await waitFor(() => expect(result.current.listings).toHaveLength(1));

            expect(result.current.listings[0]).toMatchObject({
                failure: { operationId: 1, operationName: 'ttnn.matmul' },
                failedDeviceOperations: ['Matmul'],
                ranDeviceOperationCount: 0,
                linkedRowCount: 0,
            });
        });

        it('lists nothing against a performance report from another run', async () => {
            mockRun(FAILED_SHAPES.aborted, ['Conv2d', 'Reshape']);

            const { result } = renderWithView(
                () => ({
                    failures: useAllocationFailures(useOpToPerfIdForPerfTable()),
                    match: useGetDeviceOperationListPerf(),
                    operations: useOperationsList().data,
                    report: useLinkedPerformanceReport().data,
                }),
                [[activeProfilerReportAtom, ACTIVE_REPORT]],
            );

            // Both halves loaded, so an empty answer is the link refusing, not data pending.
            await waitFor(() => {
                expect(result.current.operations).toHaveLength(3);
                expect(result.current.report?.report).toHaveLength(2);
            });

            expect(result.current.match).toEqual([]);
            expect(result.current.failures.listings).toEqual([]);
        });
    });

    // The match is memoised across call sites rather than per invocation, and
    // `useOpPerfRowScores` and `useTopNAnnotations` both use the result as a
    // `useMemo` dependency — so a copy handed out per render would silently undo
    // every downstream memo without failing any behavioural assertion.
    it('hands every consumer the same match, and keeps it across re-renders', async () => {
        const { result, rerender } = renderWithView(
            () => [useGetDeviceOperationListPerf(), useGetDeviceOperationListPerf()] as const,
            [[activeProfilerReportAtom, ACTIVE_REPORT]],
        );

        await waitFor(() => expect(result.current[0]).toHaveLength(DEVICE_OP_NAMES.length));

        expect(result.current[0]).toBe(result.current[1]);

        const beforeRerender = result.current[0];
        rerender();

        expect(result.current[0]).toBe(beforeRerender);
    });

    // #2084: only the row the merge kept is in the linked report, so without this the
    // other device's row of each operation has no op link.
    it('links every per-device row of an operation when devices are unmerged', async () => {
        const { result } = renderWithView(
            () => useOpToPerfIdForPerfTable(),
            [
                [activeProfilerReportAtom, ACTIVE_REPORT],
                [mergeDevicesAtom, false],
            ],
        );

        await waitFor(() => expect(result.current).toHaveLength(unmergedRows.length));

        const opIdByPerfId = new Map(result.current.map(({ perfId, opId }) => [perfId, opId]));

        expect(Object.fromEntries(opIdByPerfId)).toEqual({ '2': 1, '3': 1, '4': 2, '5': 2 });
        // #2177: the per-device rows come from the linked report, not a whole-run unmerged one.
        expect(getReportRequests().every((params) => params.merge_devices)).toBe(true);
    });

    it('links from the whole run, whatever else the tab is filtering', async () => {
        const { result } = renderWithView(
            () => useOpToPerfIdForPerfTable(),
            [[activeProfilerReportAtom, ACTIVE_REPORT], ...FILTERED_VIEW],
        );

        await waitFor(() => expect(result.current).toHaveLength(unmergedRows.length));

        expect(getReportRequests()).toEqual([
            expect.objectContaining({ merge_devices: true, hide_host_ops: true, tracing_mode: false }),
        ]);
        expect(getReportRequests()[0]?.start_signpost).toBeUndefined();
    });

    it('leaves the merged lookup untouched, and asks for no unmerged report, while devices are merged', async () => {
        const { result } = renderWithView(
            () => [useOpToPerfIdForPerfTable(), useOpToPerfIdFiltered()] as const,
            [[activeProfilerReportAtom, ACTIVE_REPORT]],
        );

        await waitFor(() => expect(result.current[1]).toHaveLength(DEVICE_OP_NAMES.length));

        expect(result.current[0]).toBe(result.current[1]);
        expect(getReportRequests().every((params) => params.merge_devices)).toBe(true);
    });

    it('links nothing, and asks for no unmerged report, when no operation is linked', async () => {
        const { result } = renderWithView(
            () => [useOpToPerfIdForPerfTable(), useLinkedPerformanceReport()] as const,
            [[mergeDevicesAtom, false]],
        );

        await waitFor(() => expect(result.current[1].isSuccess).toBe(true));

        expect(result.current[0]).toEqual([]);
        expect(getReportRequests().every((params) => params.merge_devices)).toBe(true);
    });

    /** Serves the merged report with `rows` in place of the fixture's merged rows. */
    const serveMergedRows = (rows: PerfTableRow[]) => {
        const serveReports = vi.mocked(axiosInstance.get).getMockImplementation()!;

        vi.mocked(axiosInstance.get).mockImplementation((url: string, config?: unknown) =>
            url.includes(Endpoints.PERFORMANCE_RESULTS_REPORT) &&
            (config as { params: RequestParams }).params.merge_devices
                ? Promise.resolve({ data: { report: [...rows], stacked_report: [], signposts: [] } })
                : serveReports(url, config as Parameters<typeof serveReports>[1]),
        );
    };

    // Consumers memoised on the lookup keep their result when there is nothing to add.
    it.each([
        // The backend could not read the merge's members, so it sent none.
        ['carry no members', DEVICE_OP_NAMES.map((_name, index) => unmergedRows[index * NUM_DEVICES]!)],
        // Rows that stand only for themselves. The backend leaves the field off these, so
        // this guards an older backend that sent the row's own id alone.
        ['stand only for themselves', mergedRows.map((row) => ({ ...row, device_row_ids: [Number(row.id)] }))],
    ])('hands back the merged lookup itself when the merged rows %s', async (_label, rows) => {
        serveMergedRows(rows as PerfTableRow[]);

        const { result } = renderWithView(
            () => [useOpToPerfIdForPerfTable(), useOpToPerfIdFiltered(), useIsFetching()] as const,
            [
                [activeProfilerReportAtom, ACTIVE_REPORT],
                [mergeDevicesAtom, false],
            ],
        );

        // Settled, so the merged rows have reached the hook rather than being still in flight.
        await waitFor(() => {
            expect(result.current[1]).toHaveLength(DEVICE_OP_NAMES.length);
            expect(result.current[2]).toBe(0);
        });

        expect(result.current[0]).toBe(result.current[1]);
    });

    it('adds no request beside the tab’s own when only devices are unmerged', async () => {
        const { result } = renderWithView(() => {
            const name = useAtomValue(activePerformanceReportFolderNameAtom);

            return [usePerformanceReport(name), useOpToPerfIdForPerfTable()] as const;
        }, [
            [activeProfilerReportAtom, ACTIVE_REPORT],
            [mergeDevicesAtom, false],
        ]);

        await waitFor(() => expect(result.current[1]).toHaveLength(unmergedRows.length));

        // The tab's unmerged view and the linked report, and nothing else.
        expect(getReportRequests()).toHaveLength(2);
        expect(getReportRequests()).toEqual(
            expect.arrayContaining([
                expect.objectContaining({ merge_devices: false }),
                expect.objectContaining({ merge_devices: true, hide_host_ops: true, tracing_mode: false }),
            ]),
        );
    });

    it('keeps its result across re-renders, and drops the unmerged rows once devices are merged again', async () => {
        const store = createStore();

        store.set(activeProfilerReportAtom, ACTIVE_REPORT);
        store.set(mergeDevicesAtom, false);

        const { result, rerender } = renderWithStore(
            () => [useOpToPerfIdForPerfTable(), useOpToPerfIdFiltered()] as const,
            store,
        );

        await waitFor(() => expect(result.current[0]).toHaveLength(unmergedRows.length));

        const beforeRerender = result.current[0];
        rerender();

        expect(result.current[0]).toBe(beforeRerender);

        act(() => store.set(mergeDevicesAtom, true));

        expect(result.current[0]).toBe(result.current[1]);
        expect(result.current[0]).toHaveLength(DEVICE_OP_NAMES.length);
    });
});
