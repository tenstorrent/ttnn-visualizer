// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * The app shell (the footer with its range slider and link status, and the report-link and
 * report-load recorders) is mounted on every route. It must read the operation summaries, not
 * the whole operations list, which carries every captured graph and stack trace: at tens of
 * thousands of operations that list costs every route seconds and gigabytes, or cannot load at
 * all. #2460
 */

import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import FooterInfobar from '../src/components/FooterInfobar';
import ReportLinkRecorder from '../src/components/ReportLinkRecorder';
import ReportLoadRecorder from '../src/components/ReportLoadRecorder';
import axiosInstance from '../src/libs/axiosInstance';
import Endpoints from '../src/definitions/Endpoints';
import { ACTIVE_MEMORY_REPORT_HEADER } from '../src/definitions/ReportHeaders';
import { REPORTS_LINKED_TOOLTIP, REPORTS_UNLINKED_TOOLTIP } from '../src/definitions/ReportLinks';
import { ReportLocation } from '../src/definitions/Reports';
import { OpType } from '../src/definitions/Performance';
import { OperationSummariesResponse, OperationSummary } from '../src/model/APIData';
import {
    activePerformanceReportAtom,
    activeProfilerReportAtom,
    performanceReportLocationAtom,
    profilerReportLocationAtom,
} from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';
import { installCapturingResizeObserver } from './helpers/capturingResizeObserver';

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

vi.mock('../src/functions/getServerConfig.ts', () => ({
    default: () => ({ SERVER_MODE: false, BASE_PATH: '/', REPORT_DATA_DIRECTORY: '/data/reports' }),
}));

vi.mock('../src/functions/createToastNotification', () => ({
    default: vi.fn(),
    createToast: vi.fn(),
    dismissToast: vi.fn(),
}));

const MEMORY_REPORT = { path: 'memory-report', reportName: 'memory-report' };
const PERFORMANCE_REPORT = { path: 'performance-report', reportName: 'performance-report' };

const summary = (id: number, deviceOperation: string, startNodeId: number | null): OperationSummary => ({
    id,
    name: `ttnn.${deviceOperation.toLowerCase()}`,
    rank: 0,
    call_site: null,
    stack_trace_source_file_id: null,
    device_operation_names: [deviceOperation],
    linkable_device_operations: {
        starts: [{ name: deviceOperation, start_node_id: startNodeId }],
        ends: [{ name: deviceOperation, start_node_id: startNodeId }],
    },
    has_error: false,
});

// The second scope's start node has no id, which the server sends as `null`. It must still
// take its place in the order, or every row after it would pair with the wrong operation.
const SUMMARIES: OperationSummariesResponse = {
    operations: [
        summary(1, 'MatmulDeviceOperation', 10),
        summary(2, 'SoftmaxDeviceOperation', null),
        summary(3, 'UnaryDeviceOperation', 30),
    ],
    next_cursor: null,
    has_more: false,
    total_count: 3,
};

const perfRow = (id: number, rawOpCode: string) => ({
    id: String(id),
    raw_op_code: rawOpCode,
    op_code: rawOpCode,
    device: '0',
    op_type: OpType.DEVICE_OP,
    device_time: '100',
});

const serveReports = (rawOpCodes: string[]) =>
    vi.mocked(axiosInstance.get).mockImplementation((url: string) => {
        const answer = (data: unknown) =>
            Promise.resolve({ data, headers: { [ACTIVE_MEMORY_REPORT_HEADER]: MEMORY_REPORT.path } });

        if (url === Endpoints.OPERATION_SUMMARIES) {
            return answer(structuredClone(SUMMARIES));
        }

        if (url.includes(Endpoints.PERFORMANCE_RESULTS_REPORT)) {
            return answer({
                report: rawOpCodes.map((name, index) => perfRow(index + 1, name)),
                stacked_report: [],
                signposts: [],
            });
        }

        if (url === Endpoints.DEVICES) {
            return answer([{ device_id: 0 }]);
        }

        if (url === Endpoints.REPORT_METADATA) {
            return answer({});
        }

        return answer([]);
    });

const renderShell = () =>
    render(
        <TestProviders
            initialAtomValues={[
                [activeProfilerReportAtom, MEMORY_REPORT],
                [activePerformanceReportAtom, PERFORMANCE_REPORT],
                [profilerReportLocationAtom, ReportLocation.LOCAL],
                [performanceReportLocationAtom, ReportLocation.LOCAL],
            ]}
        >
            <FooterInfobar />
            <ReportLinkRecorder />
            <ReportLoadRecorder />
        </TestProviders>,
    );

const requestedUrls = () => vi.mocked(axiosInstance.get).mock.calls.map(([url]) => url);

beforeEach(() => {
    vi.mocked(axiosInstance.get).mockReset();
    // The closed footer still mounts the slider, which measures its track
    installCapturingResizeObserver();
});

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

describe('the app shell', () => {
    it('reads the operation summaries, never the whole operations list', async () => {
        serveReports(['MatmulDeviceOperation', 'SoftmaxDeviceOperation', 'UnaryDeviceOperation']);
        renderShell();

        expect(await screen.findByRole('img', { name: REPORTS_LINKED_TOOLTIP })).toBeInTheDocument();
        expect(requestedUrls()).toContain(Endpoints.OPERATION_SUMMARIES);
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
    });

    it('reports the pair unlinked when the summaries do not line up with the rows', async () => {
        serveReports(['MatmulDeviceOperation', 'ConcatDeviceOperation', 'UnaryDeviceOperation']);
        renderShell();

        expect(await screen.findByRole('img', { name: REPORTS_UNLINKED_TOOLTIP })).toBeInTheDocument();
        await waitFor(() => expect(requestedUrls()).toContain(Endpoints.OPERATION_SUMMARIES));
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
    });
});
