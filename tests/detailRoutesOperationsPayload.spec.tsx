// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Operations, Operation Details, Tensors and Buffers show operations' tensors, arguments and
 * errors but draw no operation's captured graph, so they read `GET /api/operation-records`, never
 * the whole operations list with every graph and stack trace in it. #2460
 *
 * The Buffers Peak composition tab reads the server's replay of every graph, `GET /api/l1-peak`.
 *
 * The Buffers Allocation sizes tab reads the records, and the server's count of every graph's circular buffers,
 * `GET /api/circular-buffer-allocations`.
 *
 * GraphTree reads the records and the summaries, and one operation's detail only when its device
 * operations are expanded.
 */

import '@testing-library/jest-dom/vitest';
import { AxiosError, AxiosHeaders, AxiosResponse } from 'axios';
import { cleanup, render, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { Route, Routes } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import BufferSummary from '../src/routes/BufferSummary';
import GraphView from '../src/routes/GraphView';
import OperationDetails from '../src/routes/OperationDetails';
import Operations from '../src/routes/Operations';
import Tensors from '../src/routes/Tensors';
import axiosInstance from '../src/libs/axiosInstance';
import Endpoints from '../src/definitions/Endpoints';
import ROUTES from '../src/definitions/Routes';
import { ACTIVE_MEMORY_REPORT_HEADER } from '../src/definitions/ReportHeaders';
import { ReportLocation } from '../src/definitions/Reports';
import { OperationRecordsResponse } from '../src/model/APIData';
import { TAB_IDS } from '../src/definitions/BufferSummary';
import { activeProfilerReportAtom, profilerReportLocationAtom, selectedBufferSummaryTabAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';
import { installCapturingResizeObserver } from './helpers/capturingResizeObserver';
import { FakeOpGraphWorker } from './helpers/fakeOpGraphWorker';
import { buildTensor } from './helpers/operationDetailsFixtures';

vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn(), post: vi.fn() },
    getOrCreateInstanceId: () => 'test-instance',
}));

vi.mock('../src/hooks/useAPI.tsx', async (importOriginal) => {
    const actual = await importOriginal<typeof import('../src/hooks/useAPI.tsx')>();

    return {
        ...actual,
        // Asks GitHub, not the report: nothing here is about it
        useGetLatestAppVersion: () => ({ data: null, isPending: false, isError: false }),
    };
});

vi.mock('../src/functions/getServerConfig.ts', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../src/functions/getServerConfig.ts')>()),
    default: () => ({ SERVER_MODE: false, BASE_PATH: '/', REPORT_DATA_DIRECTORY: '/data/reports' }),
}));

vi.mock('../src/functions/createToastNotification', () => ({
    default: vi.fn(),
    createToast: vi.fn(),
    dismissToast: vi.fn(),
}));

const MEMORY_REPORT = { path: 'memory-report', reportName: 'memory-report' };
const PRODUCED = buildTensor({ id: 10, producers: [1], consumers: [2] });

const RECORDS: OperationRecordsResponse = {
    operations: [1, 2].map((id) => ({
        id,
        name: `ttnn.op${id}`,
        rank: 0,
        duration: 1,
        inputs: id === 2 ? [PRODUCED] : [],
        outputs: id === 1 ? [PRODUCED] : [],
        arguments: [],
        call_site: null,
        stack_trace_source_file_id: null,
        error: null,
        operationFileIdentifier: '',
    })),
    next_cursor: null,
    has_more: false,
    total_count: 2,
};

const serveReport = () =>
    vi.mocked(axiosInstance.get).mockImplementation((url: string) => {
        const answer = (data: unknown) =>
            Promise.resolve({ data, headers: { [ACTIVE_MEMORY_REPORT_HEADER]: MEMORY_REPORT.path } });

        if (url === Endpoints.OPERATION_RECORDS) {
            return answer(structuredClone(RECORDS));
        }

        if (url === Endpoints.OPERATION_SUMMARIES) {
            return answer({ operations: [], next_cursor: null, has_more: false, total_count: 0 });
        }

        if (url === Endpoints.TENSOR_LIST) {
            return answer([{ ...PRODUCED }]);
        }

        if (url === `${Endpoints.OPERATIONS_LIST}/1`) {
            return answer({ ...RECORDS.operations[0], stack_trace: '', device_operations: [], buffers: [] });
        }

        if (url === Endpoints.DEVICES) {
            return answer([{ device_id: 0 }]);
        }

        if (url === Endpoints.REPORT_METADATA) {
            return answer({});
        }

        if (url === Endpoints.L1_PEAK) {
            return answer({
                operations: [],
                top: [],
                peak: null,
                capacity_bytes: null,
                exceeds_capacity: false,
                reconciled_away_count: 0,
                unattributable_stale_address_count: 0,
                device_count: 1,
            });
        }

        return answer([]);
    });

const requestedUrls = () => vi.mocked(axiosInstance.get).mock.calls.map(([url]) => url);

const renderRoute = (path: string, pattern: string, element: ReactElement, bufferTab = TAB_IDS.L1) =>
    render(
        <TestProviders
            initialEntries={[path]}
            initialAtomValues={[
                [activeProfilerReportAtom, MEMORY_REPORT],
                [profilerReportLocationAtom, ReportLocation.LOCAL],
                [selectedBufferSummaryTabAtom, bufferTab],
            ]}
        >
            <Routes>
                <Route
                    path={pattern}
                    element={element}
                />
            </Routes>
        </TestProviders>,
    );

beforeEach(() => {
    vi.mocked(axiosInstance.get).mockReset();
    serveReport();
    installCapturingResizeObserver();
});

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

describe('routes that draw no graph', () => {
    // Each case waits for what its last reader to mount requests: the Buffers L1 plot mounts only
    // once the buffers and tensors settle, and asks for every buffer and the devices.
    it.each([
        ['Operations', ROUTES.OPERATIONS, ROUTES.OPERATIONS, <Operations key='operations' />, []],
        [
            'Operation Details',
            `${ROUTES.OPERATIONS}/1`,
            `${ROUTES.OPERATIONS}/:operationId`,
            <OperationDetails key='details' />,
            [],
        ],
        ['Tensors', ROUTES.TENSORS, ROUTES.TENSORS, <Tensors key='tensors' />, [Endpoints.TENSOR_LIST]],
        [
            'Buffers',
            ROUTES.BUFFERS,
            ROUTES.BUFFERS,
            <BufferSummary key='buffers' />,
            [Endpoints.BUFFERS_LIST, Endpoints.DEVICES],
        ],
    ])(
        '%s reads the operation records, never the whole operations list',
        async (_name, path, pattern, element, settledBy) => {
            renderRoute(path, pattern, element);

            await waitFor(() => {
                expect(requestedUrls()).toContain(Endpoints.OPERATION_RECORDS);
                settledBy.forEach((endpoint) => expect(requestedUrls()).toContain(endpoint));
            });
            expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
        },
    );

    it('the Buffers Peak composition tab reads the replay, never the whole operations list', async () => {
        const view = renderRoute(ROUTES.BUFFERS, ROUTES.BUFFERS, <BufferSummary />, TAB_IDS.PEAK);

        await waitFor(() => expect(requestedUrls()).toContain(Endpoints.L1_PEAK));
        expect(await view.findByText(/records no L1 activity/i)).toBeInTheDocument();
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
    });

    it('the Buffers Allocation sizes tab reads the records and the circular buffers, never the whole operations list', async () => {
        const view = renderRoute(ROUTES.BUFFERS, ROUTES.BUFFERS, <BufferSummary />, TAB_IDS.ALLOCATION_SIZES);

        await waitFor(() => {
            expect(requestedUrls()).toContain(Endpoints.OPERATION_RECORDS);
            expect(requestedUrls()).toContain(Endpoints.CIRCULAR_BUFFER_ALLOCATIONS);
        });
        expect(await view.findByText(/records no allocations/i)).toBeInTheDocument();
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
    });

    it('the Buffers Allocation sizes tab shows why the circular buffers could not be counted', async () => {
        const reason =
            "operation 2's captured graph is unreadable (not a list), so what it allocated cannot be counted";
        const serve = vi.mocked(axiosInstance.get).getMockImplementation()!;
        vi.mocked(axiosInstance.get).mockImplementation((url: string, config) => {
            if (url !== Endpoints.CIRCULAR_BUFFER_ALLOCATIONS) {
                return serve(url, config);
            }

            const response: AxiosResponse<{ error: string }> = {
                status: 422,
                statusText: 'Unprocessable Entity',
                data: { error: reason },
                headers: { [ACTIVE_MEMORY_REPORT_HEADER]: MEMORY_REPORT.path },
                config: { headers: new AxiosHeaders() },
            };

            return Promise.reject(new AxiosError('Request failed', 'ERR_BAD_REQUEST', undefined, undefined, response));
        });

        const view = renderRoute(ROUTES.BUFFERS, ROUTES.BUFFERS, <BufferSummary />, TAB_IDS.ALLOCATION_SIZES);

        expect(await view.findByText(reason, { exact: false })).toBeInTheDocument();
        expect(view.queryByText(/records no allocations/i)).not.toBeInTheDocument();
    });

    it('Tensors reads the records once, for its list and its producer labels alike', async () => {
        renderRoute(ROUTES.TENSORS, ROUTES.TENSORS, <Tensors />);

        await waitFor(() => expect(requestedUrls()).toContain(Endpoints.TENSOR_LIST));
        await waitFor(() => expect(requestedUrls()).toContain(Endpoints.OPERATION_RECORDS));
        expect(requestedUrls().filter((url) => url === Endpoints.OPERATION_RECORDS)).toHaveLength(1);
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
    });
});

describe('GraphTree', () => {
    it("reads the records and summaries, and no operation's graph before an expand", async () => {
        // jsdom has no Worker; the layout is not what this asks about.
        vi.stubGlobal('Worker', FakeOpGraphWorker);
        renderRoute(ROUTES.GRAPHTREE, `${ROUTES.GRAPHTREE}/:operationId?`, <GraphView />);

        await waitFor(() => {
            expect(requestedUrls()).toContain(Endpoints.OPERATION_RECORDS);
            expect(requestedUrls()).toContain(Endpoints.OPERATION_SUMMARIES);
        });
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
        expect(requestedUrls().filter((url) => url.startsWith(`${Endpoints.OPERATIONS_LIST}/`))).toEqual([]);
    });
});
