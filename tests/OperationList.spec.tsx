// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Pins how the operation list wires in errors: the callout for errors no operation shows,
 * and each operation's own error panes (#2082).
 */

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AxiosError, AxiosResponse, HttpStatusCode } from 'axios';
import OperationList from '../src/components/OperationList';
import { EventLogEvent, FilterSurface } from '../src/definitions/EventLogEvent';
import { TEST_IDS } from '../src/definitions/TestIds';
import { useGetUniqueDeviceOperationsList, useOperationRecords, useReportErrors } from '../src/hooks/useAPI';
import { OperationDescription, OperationError, ReportError } from '../src/model/APIData';
import { TestProviders } from './helpers/TestProviders';
import { mockLinkedPerformanceReport } from './helpers/linkedReports';
import { makeRawPerfRow } from './helpers/perfRowFixtures';
import { operationListFilterAtom } from '../src/store/app';

const { recordEvent, OperationListPerfData } = vi.hoisted(() => ({
    recordEvent: vi.fn(),
    OperationListPerfData: vi.fn<(props: { operation: { id: number }; totalDeviceTimeUs: number }) => null>(() => null),
}));

vi.mock('../src/functions/recordEvent', () => ({ default: recordEvent }));

const { NO_QUERY_DATA } = vi.hoisted(() => ({ NO_QUERY_DATA: [] as never[] }));

vi.mock('../src/hooks/useAPI', () => ({
    useOperationRecords: vi.fn(),
    // Stable, as a query's data is: a new array each render would rebuild the list's maps.
    useOperationSummaries: () => ({ data: NO_QUERY_DATA }),
    useAllocationFailureDetails: () => ({ data: NO_QUERY_DATA }),
    useGetUniqueDeviceOperationsList: vi.fn(),
    useLinkedPerformanceReport: vi.fn(),
    useReportErrors: vi.fn(),
}));

vi.mock('../src/hooks/useOpPerfRowScores', () => ({
    useOpPerfRowScores: () => ({ scoreByOpId: new Map(), isAvailable: false }),
}));

vi.mock('../src/components/OperationListPerfData', () => ({ default: OperationListPerfData }));

vi.mock('../src/hooks/useRestoreScrollPosition', () => ({
    default: () => ({ getListState: () => undefined, updateListState: vi.fn() }),
}));

vi.mock('../src/hooks/useScrollShade', () => ({
    default: () => ({
        hasScrolledFromTop: false,
        hasScrolledToBottom: false,
        updateScrollShade: vi.fn(),
        resetScrollShade: vi.fn(),
        shadeClasses: { top: 'top-shade', bottom: 'bottom-shade' },
    }),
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

const operationError = (overrides: Partial<OperationError> = {}): OperationError => ({
    error_type: 'RuntimeError',
    error_message: 'boom',
    stack_trace: '',
    timestamp: '',
    rank: 0,
    ...overrides,
});

const operation = (id: number, name: string, error: OperationError | null = null): OperationDescription =>
    ({
        id,
        name,
        inputs: [],
        outputs: [],
        stack_trace: '',
        device_operations: [],
        error,
        duration: 1,
        arguments: [],
    }) as unknown as OperationDescription;

const unattachedError: ReportError = {
    ...operationError({ error_type: 'incomplete_operation', error_message: 'never completed' }),
    operation_id: 0,
    operation_name: 'ttnn.conv2d',
    attached: false,
};

const listTree = (restoredQuery = '') => (
    <TestProviders initialAtomValues={[[operationListFilterAtom, restoredQuery]]}>
        <OperationList />
    </TestProviders>
);

const renderList = (operations: OperationDescription[], reportErrors: ReportError[], restoredQuery = '') => {
    vi.mocked(useOperationRecords).mockReturnValue({
        data: operations,
        error: null,
        isLoading: false,
    } as unknown as ReturnType<typeof useOperationRecords>);
    vi.mocked(useReportErrors).mockReturnValue({ data: reportErrors } as unknown as ReturnType<typeof useReportErrors>);

    return render(listTree(restoredQuery));
};

const rowFor = (container: HTMLElement, operationId: number) =>
    container.querySelector<HTMLElement>(`li.list-item-container[data-id='${operationId}']`);

beforeEach(() => {
    recordEvent.mockClear();
    OperationListPerfData.mockClear();
    vi.mocked(useGetUniqueDeviceOperationsList).mockReturnValue([]);
    mockLinkedPerformanceReport(undefined);
});

// RTL auto-cleanup is off in this project.
afterEach(cleanup);

describe('OperationList errors', () => {
    it('shows the callout for an error no operation shows', () => {
        renderList([operation(1, 'ttnn.add')], [unattachedError]);

        expect(screen.getByTestId(TEST_IDS.UNATTACHED_ERRORS)).toBeInTheDocument();
    });

    it('shows no callout when every error is on its operation', () => {
        renderList([operation(1, 'ttnn.add')], [{ ...unattachedError, attached: true }]);

        expect(screen.queryByTestId(TEST_IDS.UNATTACHED_ERRORS)).not.toBeInTheDocument();
    });

    it("shows an operation's error message, and its stack trace only when one was recorded", () => {
        const { container } = renderList(
            [
                operation(1, 'ttnn.add', operationError()),
                operation(2, 'ttnn.mul', operationError({ stack_trace: 'frame 0' })),
            ],
            [],
        );

        const withoutTrace = within(rowFor(container, 1)!);
        expect(withoutTrace.getByText('Error Message')).toBeInTheDocument();
        expect(withoutTrace.queryByText('Error Stack Trace')).not.toBeInTheDocument();

        expect(within(rowFor(container, 2)!).getByText('Error Stack Trace')).toBeInTheDocument();
    });
});

describe('OperationList row label', () => {
    it('shows the file identifier in brackets, and no brackets when there is none', () => {
        const { container } = renderList(
            [
                { ...operation(1, 'ttnn.add'), operationFileIdentifier: 'model.py:3' },
                { ...operation(2, 'ttnn.mul'), operationFileIdentifier: '' },
            ],
            [],
        );

        expect(rowFor(container, 1)).toHaveTextContent('1 ttnn.add (model.py:3)');
        expect(rowFor(container, 2)).toHaveTextContent('2 ttnn.mul');
        expect(rowFor(container, 2)).not.toHaveTextContent('()');
    });
});

describe('OperationList filter event', () => {
    const filterUsed = {
        event: EventLogEvent.FILTER_USED,
        details: { filter_surface: FilterSurface.OPERATIONS },
    };

    it('records the first query typed into the filter, once per mount', () => {
        renderList([operation(1, 'ttnn.add')], []);
        const filter = screen.getByPlaceholderText('Filter operations');

        fireEvent.change(filter, { target: { value: 'a' } });
        fireEvent.change(filter, { target: { value: 'ab' } });
        fireEvent.click(screen.getByRole('button', { name: 'Clear search query' }));
        fireEvent.change(filter, { target: { value: 'c' } });

        expect(recordEvent.mock.calls).toEqual([[filterUsed]]);
    });

    it('records nothing for clearing a query restored on return, which leaves no filter', () => {
        renderList([operation(1, 'ttnn.add')], [], 'add');

        fireEvent.click(screen.getByRole('button', { name: 'Clear search query' }));

        expect(screen.getByPlaceholderText<HTMLInputElement>('Filter operations').value).toBe('');
        expect(recordEvent).not.toHaveBeenCalled();
    });
});

describe('OperationList device time', () => {
    // Each row's latest total, as it shows after any re-render.
    const totalByRow = () =>
        new Map(OperationListPerfData.mock.calls.map(([props]) => [props.operation.id, props.totalDeviceTimeUs]));
    const timedRows = (...deviceTimes: string[]) =>
        deviceTimes.map((deviceTime) => makeRawPerfRow({ device_time: deviceTime }));
    const operations = [operation(1, 'ttnn.add'), operation(2, 'ttnn.mul')];

    it("hands every row the linked report's device time, which Operation Details divides by too", () => {
        mockLinkedPerformanceReport(timedRows('10', '30.5', ''));

        renderList(operations, []);

        expect(totalByRow()).toEqual(
            new Map([
                [1, 40.5],
                [2, 40.5],
            ]),
        );
    });

    it('hands the rows no total before the linked report loads', () => {
        renderList(operations, []);

        expect(totalByRow()).toEqual(
            new Map([
                [1, 0],
                [2, 0],
            ]),
        );
    });

    it('hands every row the new total when the linked report loads after the list', () => {
        const { rerender } = renderList(operations, []);

        expect(totalByRow()).toEqual(
            new Map([
                [1, 0],
                [2, 0],
            ]),
        );

        mockLinkedPerformanceReport(timedRows('10', '30.5'));

        rerender(listTree());

        expect(totalByRow()).toEqual(
            new Map([
                [1, 40.5],
                [2, 40.5],
            ]),
        );
    });
});

describe('OperationList when its operations cannot be read', () => {
    // The server says what to do about a report left part-way through a write (409); the
    // request's own message only says that it failed.
    it("shows the server's reason, not the request's status line", () => {
        const response = {
            status: HttpStatusCode.Conflict,
            data: { error: 'Copy or sync the report again once the run has finished.' },
        } as AxiosResponse;
        vi.mocked(useOperationRecords).mockReturnValue({
            data: undefined,
            error: new AxiosError(
                'Request failed with status code 409',
                AxiosError.ERR_BAD_REQUEST,
                undefined,
                undefined,
                response,
            ),
            isLoading: false,
        } as unknown as ReturnType<typeof useOperationRecords>);
        vi.mocked(useReportErrors).mockReturnValue({ data: [] } as unknown as ReturnType<typeof useReportErrors>);

        render(listTree());

        expect(screen.getByText(/Copy or sync the report again once the run has finished\./)).toBeInTheDocument();
        expect(screen.queryByText(/status code 409/)).not.toBeInTheDocument();
    });
});
