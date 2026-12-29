// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * The operations list reads its rows from the operation records, which carry no captured graph,
 * and each row's device operation names from the summaries, joined by operation id (#2460). The
 * filter's options, the rows a selection keeps, and the names a row lists without perf data all
 * come through that join, so this spec runs the real hooks against served bodies.
 */

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import OperationList from '../src/components/OperationList';
import axiosInstance from '../src/libs/axiosInstance';
import Endpoints from '../src/definitions/Endpoints';
import { ACTIVE_MEMORY_REPORT_HEADER } from '../src/definitions/ReportHeaders';
import { ReportLocation } from '../src/definitions/Reports';
import { OperationRecordsResponse, OperationSummariesResponse } from '../src/model/APIData';
import { activeProfilerReportAtom, profilerReportLocationAtom, selectedDeviceOperationsAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';

vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn(), post: vi.fn() },
    getOrCreateInstanceId: () => 'test-instance',
}));

vi.mock('../src/functions/getServerConfig.ts', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../src/functions/getServerConfig.ts')>()),
    default: () => ({ SERVER_MODE: false, BASE_PATH: '/', REPORT_DATA_DIRECTORY: '/data/reports' }),
}));

// jsdom lays nothing out, so the real virtualiser renders no rows; this one
// renders every row it is asked for.
vi.mock('@tanstack/react-virtual', () => ({
    useVirtualizer: ({ count }: { count: number }) => ({
        getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, key: index, start: 0 })),
        getTotalSize: () => count * 39,
        scrollOffset: 0,
        measurementsCache: [],
        measureElement: () => {},
        scrollToIndex: vi.fn(),
    }),
}));

const MEMORY_REPORT = { path: 'memory-report', reportName: 'memory-report' };

const DEVICE_OPERATION_NAMES: Record<number, string[]> = {
    1: [],
    2: ['BinaryDeviceOperation'],
    3: ['MatmulDeviceOperation', 'UnaryDeviceOperation'],
};
const OPERATION_IDS = [1, 2, 3];

const RECORDS: OperationRecordsResponse = {
    operations: OPERATION_IDS.map((id) => ({
        id,
        name: `ttnn.op${id}`,
        rank: 0,
        duration: 1,
        inputs: [],
        outputs: [],
        arguments: [],
        call_site: null,
        stack_trace_source_file_id: null,
        error: null,
        operationFileIdentifier: '',
    })),
    next_cursor: null,
    has_more: false,
    total_count: OPERATION_IDS.length,
};

const SUMMARIES: OperationSummariesResponse = {
    operations: OPERATION_IDS.map((id) => ({
        id,
        name: `ttnn.op${id}`,
        rank: 0,
        call_site: null,
        stack_trace_source_file_id: null,
        device_operation_names: DEVICE_OPERATION_NAMES[id],
        graph_device_operation_count: 0,
        linkable_device_operations: { starts: [], ends: [] },
        has_error: false,
    })),
    next_cursor: null,
    has_more: false,
    total_count: OPERATION_IDS.length,
};

const serveReport = () =>
    vi.mocked(axiosInstance.get).mockImplementation((url: string) => {
        const answer = (data: unknown) =>
            Promise.resolve({ data, headers: { [ACTIVE_MEMORY_REPORT_HEADER]: MEMORY_REPORT.path } });

        if (url === Endpoints.OPERATION_RECORDS) {
            return answer(structuredClone(RECORDS));
        }

        if (url === Endpoints.OPERATION_SUMMARIES) {
            return answer(structuredClone(SUMMARIES));
        }

        return answer([]);
    });

const renderList = (selectedDeviceOperations: string[] = []) =>
    render(
        <TestProviders
            initialAtomValues={[
                [activeProfilerReportAtom, MEMORY_REPORT],
                [profilerReportLocationAtom, ReportLocation.LOCAL],
                [selectedDeviceOperationsAtom, new Set(selectedDeviceOperations)],
            ]}
        >
            <OperationList />
        </TestProviders>,
    );

const rowFor = (container: HTMLElement, operationId: number) =>
    container.querySelector<HTMLElement>(`li.list-item-container[data-id='${operationId}']`);

const renderedRowIds = (container: HTMLElement) =>
    [...container.querySelectorAll<HTMLElement>('li.list-item-container')].map((row) => Number(row.dataset.id));

beforeEach(() => {
    vi.mocked(axiosInstance.get).mockReset();
    serveReport();
});

afterEach(cleanup);

describe('OperationList device operations', () => {
    it('offers every device operation the summaries name', async () => {
        renderList();

        await waitFor(() => expect(screen.getByText('Showing 3 operations')).toBeInTheDocument());
        fireEvent.click(screen.getByPlaceholderText('Device Operations'));

        expect(await screen.findByLabelText('BinaryDeviceOperation')).toBeInTheDocument();
        expect(screen.getByLabelText('MatmulDeviceOperation')).toBeInTheDocument();
        expect(screen.getByLabelText('UnaryDeviceOperation')).toBeInTheDocument();
    });

    it('keeps only the rows whose summary names a selected device operation', async () => {
        const { container } = renderList(['UnaryDeviceOperation']);

        await waitFor(() => expect(screen.getByText('Showing 1 of 3 operations')).toBeInTheDocument());

        expect(renderedRowIds(container)).toEqual([3]);
    });

    it("lists a row's device operations from its summary when no perf report is linked", async () => {
        const { container } = renderList();

        await waitFor(() => expect(rowFor(container, 3)).not.toBeNull());
        await waitFor(() =>
            expect(within(rowFor(container, 3)!).getByText('MatmulDeviceOperation')).toBeInTheDocument(),
        );

        const row = rowFor(container, 3)!;
        expect(within(row).getByText('UnaryDeviceOperation')).toBeInTheDocument();
        expect(within(rowFor(container, 2)!).getByText('BinaryDeviceOperation')).toBeInTheDocument();
        expect(within(rowFor(container, 2)!).queryByText('MatmulDeviceOperation')).not.toBeInTheDocument();
    });
});
