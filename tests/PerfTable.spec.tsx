// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { useAtomValue } from 'jotai';
import { useLocation } from 'react-router';
import { Mock, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import PerfTable from '../src/components/performance/PerfTable';
import { BoundType, ColumnKeys } from '../src/definitions/PerfTable';
import { TypedPerfTableRow, signpostRowDefaults } from '../src/model/PerfTable';
import { PERF_HEURISTIC_FLAG_DEFINITIONS, PerfHeuristicFlag } from '../src/definitions/PerfHeuristics';
import { HIGH_DISPATCH_THRESHOLD_US, OpType } from '../src/definitions/Performance';
import { OperationCategories } from '../src/definitions/StackedPerfTable';
import { TEST_IDS } from '../src/definitions/TestIds';
import ROUTES from '../src/definitions/Routes';
import { useGetNPEManifest, useOpToPerfIdFiltered, useOperationSummaries, usePerfMeta } from '../src/hooks/useAPI';
import { hiddenPerfTableColumnsAtom, selectedPerfRowIdAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';
import { DEFAULT_MAX_CORES } from '../src/functions/getCoreCount';
import { OperationSummary } from '../src/model/APIData';
import { focusTooltipTarget } from './helpers/focusTooltipTarget';
import { enrichRowData } from '../src/functions/enrichPerfRowData';
import { makeRawPerfRow } from './helpers/perfRowFixtures';
import { DrilldownTarget, EventLogEvent } from '../src/definitions/EventLogEvent';

const { recordEvent } = vi.hoisted(() => ({ recordEvent: vi.fn() }));

// jsdom lays nothing out, so render every row of the virtualised perf table.
vi.mock('@tanstack/react-virtual', () => import('./helpers/virtualizerRendersAllRows'));

vi.mock('../src/functions/recordEvent', () => ({ default: recordEvent }));

vi.mock('../src/hooks/useAPI.tsx', () => ({
    useGetNPEManifest: vi.fn(),
    useOpToPerfIdFiltered: vi.fn(),
    useOperationSummaries: vi.fn(),
    useOperationDetailQuery: vi.fn(() => ({ data: undefined })),
    usePerfMeta: vi.fn(),
}));

const baseRow = (
    overrides: Partial<TypedPerfTableRow> & Pick<TypedPerfTableRow, 'id' | 'raw_op_code'>,
): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        op_code: overrides.raw_op_code,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
        ...overrides,
    }) as unknown as TypedPerfTableRow;

const signpostRow = (id: number): TypedPerfTableRow =>
    ({
        ...signpostRowDefaults,
        id,
        op_code: '---SIGNPOST---',
        raw_op_code: '---SIGNPOST---',
    }) as unknown as TypedPerfTableRow;

const matmulRow = baseRow({ id: 1, raw_op_code: 'Matmul', op: 11 });
const missingRow = baseRow({ id: 2, raw_op_code: 'Reshape MISSING', op: undefined });
const unmappedRow = baseRow({ id: 3, raw_op_code: 'AddOp', op: undefined });
const signpost = signpostRow(4);

interface RenderTableOptions {
    comparisonData?: TypedPerfTableRow[][];
    activeReportComparisonIndex?: number | null;
    hiddenColumns?: ColumnKeys[];
    hiliteHighDispatch?: boolean;
    hasL1PressureData?: boolean;
    provideMatmulAdvice?: boolean;
}

function renderTable(rows: TypedPerfTableRow[], options: RenderTableOptions = {}) {
    const {
        comparisonData = [],
        activeReportComparisonIndex = null,
        hiddenColumns = [],
        hiliteHighDispatch = false,
        hasL1PressureData = false,
        provideMatmulAdvice = false,
    } = options;

    return render(
        <TestProviders initialAtomValues={[[hiddenPerfTableColumnsAtom, hiddenColumns]]}>
            <PerfTable
                data={rows}
                comparisonData={comparisonData}
                filters={null}
                provideMatmulAdvice={provideMatmulAdvice}
                hiliteHighDispatch={hiliteHighDispatch}
                reportFolderName='unit-test'
                maxCores={DEFAULT_MAX_CORES}
                activeReportComparisonIndex={activeReportComparisonIndex}
                hasL1PressureData={hasL1PressureData}
            />
        </TestProviders>,
    );
}

afterEach(cleanup);

beforeEach(() => {
    recordEvent.mockClear();
    (useGetNPEManifest as Mock).mockReturnValue({ data: [], error: null });
    // Reset per test: a value left by an earlier test would make results depend on run order.
    (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
    (useOperationSummaries as Mock).mockReturnValue({ data: [] });
    (usePerfMeta as Mock).mockReturnValue({ data: null, isLoading: false });
});

describe('PerfTable rows without a unique id', () => {
    it('renders every row when normalisation placeholders share an id or have none', () => {
        const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
        const placeholderWithoutId = baseRow({ id: null as unknown as number, raw_op_code: 'MISSING - Conv2d' });
        const placeholderSharingId = baseRow({ id: matmulRow.id, raw_op_code: 'MISSING - Softmax' });

        try {
            renderTable([matmulRow, placeholderWithoutId, placeholderSharingId, placeholderWithoutId]);

            const rowTexts = Array.from(document.querySelectorAll('tbody tr')).map((row) => row.textContent);

            expect(rowTexts).toHaveLength(4);
            expect(rowTexts.filter((text) => text?.includes('MISSING - Conv2d'))).toHaveLength(2);
            expect(rowTexts.some((text) => text?.includes('MISSING - Softmax'))).toBe(true);
            expect(consoleError.mock.calls.filter(([message]) => String(message).includes('same key'))).toEqual([]);
        } finally {
            // A failed assertion must not leave console.error muted for the rest of the file.
            consoleError.mockRestore();
        }
    });
});

describe('PerfTable Matmul advice', () => {
    const adviceMatmul = baseRow({ id: 1, raw_op_code: 'Matmul', op: 11, advice: ['Use more cores', 'Try bfloat8_b'] });
    const softmax = baseRow({ id: 2, raw_op_code: 'Softmax', op: 12, advice: ['Unused'] });
    const comparisonMatmul = baseRow({ id: 1, raw_op_code: 'Matmul', op: 11 });
    const comparisonSoftmax = baseRow({ id: 2, raw_op_code: 'Softmax', op: 12 });

    it('follows a Matmul row and its comparison rows with its advice, across every column', () => {
        renderTable([adviceMatmul, softmax], {
            provideMatmulAdvice: true,
            comparisonData: [[comparisonMatmul, comparisonSoftmax]],
        });

        const bodyRows = Array.from(document.querySelectorAll<HTMLTableRowElement>('tbody tr'));
        const adviceCell = bodyRows[2].querySelector<HTMLTableCellElement>('td.advice')!;
        const columnCount = document.querySelectorAll('thead th').length;

        expect(bodyRows).toHaveLength(5);
        expect(bodyRows[1]).toHaveClass('comparison-row');
        expect(adviceCell.colSpan).toBe(columnCount);
        expect(
            within(adviceCell)
                .getAllByRole('listitem')
                .map((item) => item.textContent),
        ).toEqual(['Use more cores', 'Try bfloat8_b']);
        expect(bodyRows[3]).toHaveTextContent('Softmax');
        expect(bodyRows[4]).toHaveClass('comparison-row');
        expect(document.querySelectorAll('td.advice')).toHaveLength(1);
    });
});

// #2084: with devices unmerged, each device's row of a linked op carries the same `op`.
describe('PerfTable per-device rows of one operation', () => {
    const l1Pressure = {
        l1_fullness_percent: 87.5,
        l1_free_segments: 3,
        l1_largest_free: 1024,
        l1_largest_free_percent: 12.5,
    };
    const deviceRows = [
        baseRow({ id: 1, raw_op_code: 'Matmul', op: 11, device: 0, ...l1Pressure }),
        baseRow({ id: 2, raw_op_code: 'Matmul', op: 11, device: 1, ...l1Pressure }),
    ];

    it('enables the tensor-drawer trigger on every device’s row', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable(deviceRows);

        const triggers = screen.getAllByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);

        expect(triggers).toHaveLength(2);
        triggers.forEach((trigger) => expect(trigger).toBeEnabled());
    });

    // L1 pressure is one snapshot per TTNN op, so it shows once per op as it does merged.
    it('shows the op’s L1 pressure once, on its first row', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable(deviceRows, { hasL1PressureData: true });

        const [firstRow, secondRow] = screen
            .getAllByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)
            .map((trigger) => trigger.closest('tr')!);

        expect(within(firstRow).getByText('87.5%')).toBeInTheDocument();
        expect(within(secondRow).queryByText('87.5%')).toBeNull();
    });
});

describe('PerfTable tensor-drawer trigger column', () => {
    it('renders an enabled trigger button on synced data rows', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable([matmulRow]);

        const triggers = screen.getAllByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);
        expect(triggers).toHaveLength(1);
        expect(triggers[0]).toBeEnabled();
    });

    it('omits the trigger button entirely on signpost rows', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable([matmulRow, signpost]);

        const signpostCell = screen.getByText('---SIGNPOST---').closest('tr')!;
        expect(within(signpostCell).queryByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)).toBeNull();
    });

    it('disables the trigger button for rows with no linked memory report operation', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable([unmappedRow]);

        expect(screen.getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)).toBeDisabled();
    });

    it('disables the trigger button when reports are not synced', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
        renderTable([matmulRow]);

        expect(screen.getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)).toBeDisabled();
    });

    it('marks the row as selected when the trigger is clicked', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable([matmulRow]);

        const trigger = screen.getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);
        fireEvent.click(trigger);

        expect(trigger.closest('tr')).toHaveClass('is-selected');
    });

    it('records opening the tensor details once per click', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable([matmulRow]);

        fireEvent.click(screen.getByRole('button', { name: 'View tensor details for Matmul' }));

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith({
            event: EventLogEvent.DRILLDOWN_OPENED,
            details: { drilldown_target: DrilldownTarget.TENSOR_DETAILS },
        });
    });

    it('records nothing for a re-click on the row whose drawer is already open', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable([matmulRow]);

        fireEvent.click(screen.getByRole('button', { name: 'View tensor details for Matmul' }));
        fireEvent.click(screen.getByRole('button', { name: 'View tensor details for Matmul' }));

        expect(recordEvent).toHaveBeenCalledOnce();
    });

    it('renders the trigger on the comparison sub-row that holds the active report (comparison-report tab)', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);

        // Comparison-report tab layout: primary `data` rows are the selected comparison
        // report, and `comparisonData[0]` rows are the active profiler report.
        const comparisonReportRow = baseRow({ id: 99, raw_op_code: 'Matmul', op: undefined });
        const activeReportSubRow = baseRow({ id: 11, raw_op_code: 'Matmul', op: 11 });

        renderTable([comparisonReportRow], {
            comparisonData: [[activeReportSubRow]],
            activeReportComparisonIndex: 0,
        });

        const triggers = screen.getAllByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);
        expect(triggers).toHaveLength(1);

        const triggerRow = triggers[0].closest('tr')!;
        expect(triggerRow).toHaveClass('comparison-row');
        expect(triggers[0]).toBeEnabled();
    });

    it('highlights the row that matches the hydrated selectedPerfRowIdAtom', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);

        render(
            <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, matmulRow.id]]}>
                <PerfTable
                    data={[matmulRow, missingRow]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
            </TestProviders>,
        );

        const matmulCell = screen.getByText('Matmul').closest('tr')!;
        const missingCell = screen.getByText(/Reshape MISSING/).closest('tr')!;

        expect(matmulCell).toHaveClass('is-selected');
        expect(missingCell).not.toHaveClass('is-selected');
    });

    // Regression guard for the clean-up effect inside `PerfTable` that resets
    // `selectedPerfRowIdAtom` whenever the table can no longer show the drawer
    // (no op-id sync, no active-report rows). Without this, a stale selection
    // from a previous render would silently re-open the drawer once sync returns.
    it('clears selectedPerfRowIdAtom when the reports become unsynced', () => {
        let opIdMapping: { opId: number; perfId: string }[] = [{ opId: 11, perfId: '1' }];
        (useOpToPerfIdFiltered as Mock).mockImplementation(() => opIdMapping);

        const { rerender } = render(
            <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, matmulRow.id]]}>
                <PerfTable
                    data={[matmulRow]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
                <SelectedRowProbe />
            </TestProviders>,
        );

        expect(screen.getByText('Matmul').closest('tr')).toHaveClass('is-selected');
        expect(screen.getByTestId('selected-row-probe')).toHaveTextContent('1');
        expect(screen.getByTestId(TEST_IDS.PERF_TENSOR_DRAWER)).toBeInTheDocument();

        opIdMapping = [];
        rerender(
            <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, matmulRow.id]]}>
                <PerfTable
                    data={[matmulRow]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
                <SelectedRowProbe />
            </TestProviders>,
        );

        expect(screen.getByText('Matmul').closest('tr')).not.toHaveClass('is-selected');
        expect(screen.getByTestId('selected-row-probe')).toHaveTextContent('null');
        expect(screen.queryByTestId(TEST_IDS.PERF_TENSOR_DRAWER)).not.toBeInTheDocument();
    });

    // Regression guard for the second clean-up branch: if filters or the range
    // slider drop the selected row from `activeReportRows` while other rows
    // remain (drawer still showable), the selection must be cleared so it can't
    // silently re-open later when the row reappears.
    it('clears selectedPerfRowIdAtom when the selected row is filtered out of activeReportRows', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);

        const otherRow = baseRow({ id: 7, raw_op_code: 'OtherOp', op: 12 });

        const { rerender } = render(
            <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, matmulRow.id]]}>
                <PerfTable
                    data={[matmulRow, otherRow]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
                <SelectedRowProbe />
            </TestProviders>,
        );

        expect(screen.getByText('Matmul').closest('tr')).toHaveClass('is-selected');
        expect(screen.getByTestId('selected-row-probe')).toHaveTextContent('1');

        rerender(
            <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, matmulRow.id]]}>
                <PerfTable
                    data={[otherRow]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
                <SelectedRowProbe />
            </TestProviders>,
        );

        // Matmul cell renders inside the table body; the drawer header still
        // surfaces the row's op code from the previous selection until the
        // Drawer animates closed, so scope the lookup to the table.
        const tableBody = screen.getByRole('table').querySelector('tbody')!;
        expect(within(tableBody).queryByText('Matmul')).not.toBeInTheDocument();
        expect(screen.getByTestId('selected-row-probe')).toHaveTextContent('null');
    });
});

describe('PerfTable loading state', () => {
    beforeEach(() => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
    });

    it('renders the skeleton instead of data rows while loading', () => {
        render(
            <TestProviders>
                <PerfTable
                    data={[matmulRow]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                    isLoading
                />
            </TestProviders>,
        );

        const skeleton = screen.getByTestId(TEST_IDS.PERF_TABLE_SKELETON);
        expect(skeleton).toBeInTheDocument();
        expect(skeleton).toHaveAttribute('aria-busy', 'true');
        // No real data rows or footer totals leak through while loading
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)).toBeNull();
    });

    it('keeps the device-architecture strip mounted while loading (scoped skeleton)', () => {
        render(
            <TestProviders>
                <PerfTable
                    data={[]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                    isLoading
                />
            </TestProviders>,
        );

        expect(screen.getByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeInTheDocument();
        expect(screen.getByText('Arch:')).toBeInTheDocument();
    });

    it('shows the empty state rather than the skeleton when not loading and there are no rows', () => {
        render(
            <TestProviders>
                <PerfTable
                    data={[]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
            </TestProviders>,
        );

        expect(screen.queryByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeNull();
        expect(screen.getByText('No data to display')).toBeInTheDocument();
    });
});

describe('PerfTable layout', () => {
    it('renders the table inside the focusable scroll region the sticky header pins to', () => {
        renderTable([matmulRow]);

        const region = screen.getByRole('region', { name: 'Performance table' });
        const table = within(region).getByRole('table');
        expect(region).toHaveClass('perf-table-scroll');
        expect(region).toHaveAttribute('tabindex', '0');
        expect(table.querySelector('thead')).toHaveClass('table-header');
    });

    it('renders no scroll region for the empty state', () => {
        renderTable([]);

        expect(screen.getByText('No data to display')).toBeInTheDocument();
        expect(screen.queryByRole('region', { name: 'Performance table' })).toBeNull();
    });
});

const summary = (id: number, name: string, file: string, line: number) =>
    ({
        id,
        name,
        rank: 0,
        call_site: { file, line, function: 'forward' },
        stack_trace_source_file_id: null,
        device_operation_names: [],
        graph_device_operation_count: 0,
        linkable_device_operations: { starts: [], ends: [] },
        has_error: false,
    }) as OperationSummary;

describe('PerfTable OP column', () => {
    // An id can repeat in a report; the label names the first, as the link opens it. #2460
    it("labels an op by its summary's name and call site, the first summary when ids repeat", async () => {
        (useOperationSummaries as Mock).mockReturnValue({
            data: [summary(11, 'ttnn.matmul', '/models/first.py', 3), summary(11, 'ttnn.add', '/models/last.py', 9)],
        });
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
        renderTable([baseRow({ id: 1, raw_op_code: 'Matmul', op: 11 })]);

        focusTooltipTarget(screen.getByRole('link', { name: '11' }));

        expect(await screen.findByText(/ttnn\.matmul \(first\.py:3\)/)).toBeInTheDocument();
        expect(screen.queryByText(/ttnn\.add/)).not.toBeInTheDocument();
    });
});

describe('PerfTable column visibility', () => {
    // One row, one budget: Available Cores is shown only because the capture has a sub-device.
    it('renders Sub Device and Available Cores on a capture with a sub-device', () => {
        renderTable([
            baseRow({
                id: 1,
                raw_op_code: 'Matmul',
                sub_device_id: 'subdevice-7',
                available_cores: 108,
            }),
        ]);

        const table = screen.getByRole('table');
        expect(within(table).getByText('Sub Device')).toBeInTheDocument();
        expect(within(table).getByText('subdevice-7')).toBeInTheDocument();
        expect(within(table).getByText('Available Cores')).toBeInTheDocument();
        expect(within(table).getByText('108')).toBeInTheDocument();
    });

    it('hides Available Cores when every op has the same budget and no sub-device (#2654)', () => {
        renderTable([
            baseRow({ id: 1, raw_op_code: 'Matmul', available_cores: 64 }),
            baseRow({ id: 2, raw_op_code: 'Add', available_cores: 64 }),
        ]);

        expect(within(screen.getByRole('table')).queryByText('Available Cores')).not.toBeInTheDocument();
    });

    it('shows Available Cores when ops have different budgets', () => {
        renderTable([
            baseRow({ id: 1, raw_op_code: 'Matmul', available_cores: 64 }),
            baseRow({ id: 2, raw_op_code: 'Add', available_cores: 48 }),
        ]);

        expect(within(screen.getByRole('table')).getByText('Available Cores')).toBeInTheDocument();
    });

    it('shows Available Cores when only a comparison report has a different budget', () => {
        renderTable([baseRow({ id: 1, raw_op_code: 'Matmul', available_cores: 64 })], {
            comparisonData: [[baseRow({ id: 99, raw_op_code: 'Matmul', available_cores: 48 })]],
        });

        expect(within(screen.getByRole('table')).getByText('Available Cores')).toBeInTheDocument();
    });

    it('does not count a blank budget as a second budget', () => {
        renderTable([
            baseRow({ id: 1, raw_op_code: 'Matmul', available_cores: 64 }),
            baseRow({ id: 2, raw_op_code: 'Add', available_cores: null }),
        ]);

        expect(within(screen.getByRole('table')).queryByText('Available Cores')).not.toBeInTheDocument();
    });

    it('does not count an empty sub-device id as a sub-device', () => {
        renderTable([
            baseRow({ id: 1, raw_op_code: 'Matmul', sub_device_id: '', available_cores: 64 }),
            baseRow({ id: 2, raw_op_code: 'Add', sub_device_id: '', available_cores: 64 }),
        ]);

        const table = screen.getByRole('table');
        expect(within(table).queryByText('Sub Device')).not.toBeInTheDocument();
        expect(within(table).queryByText('Available Cores')).not.toBeInTheDocument();
    });

    it('renders the Sub Device value on comparison rows', () => {
        const comparisonRow = baseRow({
            id: 99,
            raw_op_code: 'Matmul',
            sub_device_id: 'comparison-subdevice',
            available_cores: 72,
        });

        renderTable([matmulRow], { comparisonData: [[comparisonRow]] });

        const comparisonTableRow = screen.getByText('comparison-subdevice').closest('tr');
        expect(comparisonTableRow).toHaveClass('comparison-row');
        expect(within(comparisonTableRow as HTMLElement).getByText('72')).toBeInTheDocument();
    });

    it('shows the Overlap column after Op-to-Op Gap when an op overlapped (#2240)', () => {
        renderTable([baseRow({ id: 1, raw_op_code: 'Matmul', overlap: 4321 })]);

        const table = screen.getByRole('table');
        const headers = Array.from(table.querySelectorAll('thead th')).map((cell) => cell.textContent);

        expect(headers.indexOf('Overlap')).toBe(headers.indexOf('Op-to-Op Gap') + 1);
        expect(within(table).getByText(/4,?321/)).toBeInTheDocument();
    });

    // tt-perf-report leaves a measured zero blank, but a zero or a signpost's default must not show the column either
    it('hides the Overlap column when no op overlapped', () => {
        renderTable([
            baseRow({ id: 1, raw_op_code: 'Matmul', overlap: null }),
            baseRow({ id: 2, raw_op_code: 'Matmul', overlap: 0 }),
            signpostRow(3),
        ]);

        expect(within(screen.getByRole('table')).queryByText('Overlap')).not.toBeInTheDocument();
    });

    it('shows the Overlap column when only a comparison report overlapped', () => {
        const comparisonRow = baseRow({ id: 99, raw_op_code: 'Matmul', overlap: 8765 });

        renderTable([matmulRow], { comparisonData: [[comparisonRow]] });

        const comparisonTableRow = screen.getByText(/8,?765/).closest('tr');
        expect(screen.getByRole('table')).toHaveTextContent('Overlap');
        expect(comparisonTableRow).toHaveClass('comparison-row');
    });

    it('renders the op category beside OP Code', () => {
        renderTable([baseRow({ id: 1, raw_op_code: 'AllGather', op_category: OperationCategories.CCL })]);

        const table = screen.getByRole('table');
        const headers = Array.from(table.querySelectorAll('thead th')).map((cell) => cell.textContent);

        expect(headers.indexOf('Category')).toBe(headers.indexOf('OP Code') + 1);
        expect(within(table).getByText(OperationCategories.CCL)).toBeInTheDocument();
    });

    it('keeps the Host category on a host op, whose other device columns are blank', () => {
        renderTable([
            baseRow({
                id: 1,
                raw_op_code: 'aten::embedding (torch)',
                bound: BoundType.HOST,
                op_category: OperationCategories.HOST,
            }),
        ]);

        expect(within(screen.getByRole('table')).getByText(OperationCategories.HOST)).toBeInTheDocument();
    });

    it('renders the op category on comparison rows', () => {
        const comparisonRow = baseRow({ id: 99, raw_op_code: 'Tilize', op_category: OperationCategories.DM });

        renderTable([matmulRow], { comparisonData: [[comparisonRow]] });

        expect(screen.getByText(OperationCategories.DM).closest('tr')).toHaveClass('comparison-row');
    });

    describe('sorting with comparison reports', () => {
        const sortByCategory = () => fireEvent.click(screen.getByRole('button', { name: /^Category/ }));
        // Each comparison sub-row must sit directly under the primary row it was aligned with.
        const rowOpCodes = () =>
            Array.from(screen.getByRole('table').querySelectorAll('tbody tr')).map((tableRow) =>
                ['AllGather', 'Matmul', 'Reshape MISSING'].find((opCode) => tableRow.textContent?.includes(opCode)),
            );

        it('keeps comparison rows with their primary row when categories differ', () => {
            renderTable(
                [
                    baseRow({ id: 1, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE }),
                    baseRow({ id: 2, raw_op_code: 'AllGather', op_category: OperationCategories.CCL }),
                ],
                {
                    comparisonData: [
                        [
                            baseRow({ id: 11, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE }),
                            baseRow({ id: 12, raw_op_code: 'AllGather', op_category: OperationCategories.OTHER }),
                        ],
                    ],
                },
            );

            sortByCategory();

            expect(rowOpCodes()).toEqual(['AllGather', 'AllGather', 'Matmul', 'Matmul']);
        });

        it('keeps a missing-op placeholder with its primary row', () => {
            renderTable(
                [
                    baseRow({ id: 1, raw_op_code: 'AllGather', op_category: OperationCategories.CCL }),
                    baseRow({ id: 2, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE }),
                ],
                {
                    comparisonData: [
                        [
                            baseRow({ id: 11, raw_op_code: 'Reshape MISSING', op_category: null }),
                            baseRow({ id: 12, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE }),
                        ],
                    ],
                },
            );

            sortByCategory();

            expect(rowOpCodes()).toEqual(['AllGather', 'Reshape MISSING', 'Matmul', 'Matmul']);
        });

        it('renders an empty sub-row where a comparison report is shorter', () => {
            renderTable(
                [
                    baseRow({ id: 1, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE }),
                    baseRow({ id: 2, raw_op_code: 'AllGather', op_category: OperationCategories.CCL }),
                ],
                {
                    comparisonData: [
                        [baseRow({ id: 11, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE })],
                    ],
                },
            );

            sortByCategory();

            expect(rowOpCodes()).toEqual(['AllGather', undefined, 'Matmul', 'Matmul']);
        });

        it('sorts descending without separating a missing-op placeholder from its primary row', () => {
            renderTable(
                [
                    // TM sorts first descending, so the placeholder's primary row must lead.
                    baseRow({ id: 1, raw_op_code: 'AllGather', op_category: OperationCategories.TM }),
                    baseRow({ id: 2, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE }),
                ],
                {
                    comparisonData: [
                        [
                            baseRow({ id: 11, raw_op_code: 'Reshape MISSING', op_category: null }),
                            baseRow({ id: 12, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE }),
                        ],
                    ],
                },
            );

            sortByCategory();
            sortByCategory();

            expect(rowOpCodes()).toEqual(['AllGather', 'Reshape MISSING', 'Matmul', 'Matmul']);
        });

        it('keeps sub-rows aligned when sorting a numeric column whose values differ between reports', () => {
            renderTable(
                [
                    baseRow({ id: 1, raw_op_code: 'AllGather', device_time: 10 }),
                    baseRow({ id: 2, raw_op_code: 'Matmul', device_time: 5 }),
                ],
                {
                    comparisonData: [
                        [
                            baseRow({ id: 11, raw_op_code: 'AllGather', device_time: 1 }),
                            baseRow({ id: 12, raw_op_code: 'Matmul', device_time: 20 }),
                        ],
                    ],
                },
            );

            fireEvent.click(screen.getByRole('button', { name: /^Device Time/ }));

            expect(rowOpCodes()).toEqual(['Matmul', 'Matmul', 'AllGather', 'AllGather']);
        });

        it('leaves sub-rows in source order when the sort does not change the primary order', () => {
            renderTable(
                [
                    baseRow({ id: 1, raw_op_code: 'AllGather', device_time: 5 }),
                    baseRow({ id: 2, raw_op_code: 'Matmul', device_time: 10 }),
                ],
                {
                    comparisonData: [
                        [
                            baseRow({ id: 11, raw_op_code: 'AllGather', device_time: 20 }),
                            baseRow({ id: 12, raw_op_code: 'Matmul', device_time: 1 }),
                        ],
                    ],
                },
            );

            fireEvent.click(screen.getByRole('button', { name: /^Device Time/ }));

            expect(rowOpCodes()).toEqual(['AllGather', 'AllGather', 'Matmul', 'Matmul']);
        });

        describe('on a comparison-report tab', () => {
            // The primary rows are the selected comparison report; comparisonData[0] holds the
            // active profiler report, whose sub-rows carry the tensor drawer trigger.
            const comparisonReportRows = [
                baseRow({ id: 1, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE, op: undefined }),
                baseRow({ id: 2, raw_op_code: 'AllGather', op_category: OperationCategories.CCL, op: undefined }),
            ];

            it('opens the drawer on the active report row aligned with the primary row', () => {
                (useOpToPerfIdFiltered as Mock).mockReturnValue([
                    { opId: 21, perfId: '11' },
                    { opId: 22, perfId: '12' },
                ]);
                renderTable(comparisonReportRows, {
                    comparisonData: [
                        [
                            baseRow({
                                id: 11,
                                raw_op_code: 'Matmul',
                                op_category: OperationCategories.COMPUTE,
                                op: 21,
                            }),
                            baseRow({
                                id: 12,
                                raw_op_code: 'AllGather',
                                op_category: OperationCategories.OTHER,
                                op: 22,
                            }),
                        ],
                    ],
                    activeReportComparisonIndex: 0,
                });

                sortByCategory();

                const [firstTrigger] = screen.getAllByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);
                fireEvent.click(firstTrigger);

                const selectedRow = firstTrigger.closest('tr')!;
                expect(selectedRow).toHaveClass('comparison-row', 'is-selected');
                expect(selectedRow).toHaveTextContent('AllGather');
                expect(selectedRow.previousElementSibling).toHaveTextContent('AllGather');
            });

            it('puts no trigger on the gap where the active report is shorter', () => {
                (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 21, perfId: '11' }]);
                renderTable(comparisonReportRows, {
                    comparisonData: [
                        [baseRow({ id: 11, raw_op_code: 'Matmul', op_category: OperationCategories.COMPUTE, op: 21 })],
                    ],
                    activeReportComparisonIndex: 0,
                });

                sortByCategory();

                const triggers = screen.getAllByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);
                expect(triggers).toHaveLength(1);
                expect(triggers[0].closest('tr')).toHaveTextContent('Matmul');
                expect(rowOpCodes()).toEqual(['AllGather', undefined, 'Matmul', 'Matmul']);
            });
        });
    });

    it('keeps OP Code visible even when it is listed as hidden', () => {
        renderTable([matmulRow], { hiddenColumns: [ColumnKeys.OpCode, ColumnKeys.DeviceTime] });

        const table = screen.getByRole('table');
        expect(within(table).getByText('OP Code')).toBeInTheDocument();
        expect(within(table).queryByText('Device Time')).not.toBeInTheDocument();
    });

    it('keeps footer cells aligned when Device and Type are hidden', () => {
        renderTable([matmulRow], { hiddenColumns: [ColumnKeys.Device, ColumnKeys.BufferType] });

        const footerCells = screen.getByRole('table').querySelectorAll('tfoot td');
        const visibleHeaderCount = screen.getByRole('table').querySelectorAll('thead th').length;
        const footerSpanTotal =
            Array.from(footerCells)
                .slice(1)
                .reduce((total, cell) => total + Number(cell.getAttribute('colspan') ?? 1), 0) ?? 0;

        expect(footerSpanTotal).toBe(visibleHeaderCount - 1);
    });

    it('gives OP Code a colspan that covers the visible grouped columns', () => {
        renderTable([matmulRow]);

        const table = screen.getByRole('table');
        expect(within(table).getByText('Flags')).toBeInTheDocument();

        const opCodeFooter = Array.from(table.querySelectorAll('tfoot td')).find((cell) =>
            cell.textContent?.includes('device ops'),
        );

        expect(Number(opCodeFooter?.getAttribute('colspan'))).toBe(5);
    });

    it('counts a negative op-to-op gap as 0 in the footer total (#2655)', () => {
        // A partitioned capture keeps the gap negative where an op started before its predecessor finished.
        renderTable([
            baseRow({ id: 1, raw_op_code: 'Matmul', op_to_op_gap: 7 }),
            baseRow({ id: 2, raw_op_code: 'Add', op_to_op_gap: -4 }),
        ]);

        const footer = screen.getByRole('table').querySelector('tfoot')!;

        expect(within(footer).getByText('7 µs')).toBeInTheDocument();
    });
});

describe('PerfTable heuristic flags column', () => {
    it('renders flag chips when heuristicFlags are present on a row', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
        const flaggedRow = baseRow({
            id: 10,
            raw_op_code: 'Matmul',
            heuristicFlags: [PerfHeuristicFlag.DRAM_BOUND],
            heuristicFlagDetails: { [PerfHeuristicFlag.DRAM_BOUND]: 'Bound: DRAM' },
        });

        renderTable([flaggedRow]);

        const flagsContainer = screen.getByTestId(TEST_IDS.PERF_HEURISTIC_FLAGS);
        expect(flagsContainer).toBeInTheDocument();
        expect(
            within(flagsContainer).getByText(PERF_HEURISTIC_FLAG_DEFINITIONS[PerfHeuristicFlag.DRAM_BOUND].shortLabel),
        ).toBeInTheDocument();
    });

    it('renders no flag container when heuristicFlags are absent', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
        renderTable([matmulRow]);

        expect(screen.queryByTestId(TEST_IDS.PERF_HEURISTIC_FLAGS)).toBeNull();
    });

    it('renders multiple flag chips on one row', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
        const flaggedRow = baseRow({
            id: 10,
            raw_op_code: 'Matmul',
            heuristicFlags: [
                PerfHeuristicFlag.DRAM_BOUND,
                PerfHeuristicFlag.LOW_UTILISATION,
                PerfHeuristicFlag.UNDERUTILISED_CORES,
            ],
        });

        renderTable([flaggedRow]);

        const flags = screen.getAllByTestId(TEST_IDS.PERF_HEURISTIC_FLAG);
        expect(flags).toHaveLength(3);
    });

    it('renders flag chips on a comparison sub-row', () => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);

        const comparisonReportRow = baseRow({ id: 99, raw_op_code: 'Matmul', op: undefined });
        const activeReportSubRow = baseRow({
            id: 11,
            raw_op_code: 'Matmul',
            op: 11,
            heuristicFlags: [PerfHeuristicFlag.DRAM_BOUND],
        });

        renderTable([comparisonReportRow], {
            comparisonData: [[activeReportSubRow]],
            activeReportComparisonIndex: 0,
        });

        const flagsContainer = screen.getByTestId(TEST_IDS.PERF_HEURISTIC_FLAGS);
        expect(flagsContainer.closest('tr')).toHaveClass('comparison-row');
    });
});

describe('PerfTable NPE timeline link', () => {
    // The smoke test clicks this button to reach /api/performance/npe/timeline, and
    // the committed fixture is built so a manifest entry joins a report row. Pinning
    // the join here means a break shows up in unit tests rather than only in the
    // five-leg Playwright matrix.
    const npeRow = (globalCallCount: number) =>
        baseRow({ id: 1, raw_op_code: 'Matmul', op: 11, global_call_count: globalCallCount } as never);

    beforeEach(() => {
        (useOpToPerfIdFiltered as Mock).mockReturnValue([{ opId: 11, perfId: '1' }]);
    });

    it('renders the link when a manifest entry matches the row global call count', () => {
        (useGetNPEManifest as Mock).mockReturnValue({
            data: [{ global_call_count: 2049, file: '_ID2049.npeviz.zst' }],
            error: null,
        });

        renderTable([npeRow(2049)]);

        expect(screen.getByTestId(TEST_IDS.PERF_NPE_LINK)).toBeInTheDocument();
    });

    it('labels the link for screen readers rather than leaving an icon-only button', () => {
        (useGetNPEManifest as Mock).mockReturnValue({
            data: [{ global_call_count: 2049, file: '_ID2049.npeviz.zst' }],
            error: null,
        });

        renderTable([npeRow(2049)]);

        expect(screen.getByRole('button', { name: 'Launch NPE timeline for Matmul' })).toBeInTheDocument();
    });

    it('omits the link when no manifest entry matches the row', () => {
        (useGetNPEManifest as Mock).mockReturnValue({
            data: [{ global_call_count: 4097, file: '_ID4097.npeviz.zst' }],
            error: null,
        });

        renderTable([npeRow(2049)]);

        expect(screen.queryByTestId(TEST_IDS.PERF_NPE_LINK)).toBeNull();
    });

    it('omits the link when the manifest is empty', () => {
        (useGetNPEManifest as Mock).mockReturnValue({ data: [], error: null });

        renderTable([npeRow(2049)]);

        expect(screen.queryByTestId(TEST_IDS.PERF_NPE_LINK)).toBeNull();
    });

    it('opens the matching NPE timeline when the link is clicked', () => {
        (useGetNPEManifest as Mock).mockReturnValue({
            data: [{ global_call_count: 2049, file: '_ID2049.npeviz.zst' }],
            error: null,
        });

        render(
            <TestProviders>
                <PerfTable
                    data={[npeRow(2049)]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
                <LocationProbe />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('button', { name: 'Launch NPE timeline for Matmul' }));

        expect(screen.getByTestId('location-probe')).toHaveTextContent(`${ROUTES.NPE}/_ID2049.npeviz.zst`);
    });

    it('opens the first manifest entry for a repeated call count', () => {
        (useGetNPEManifest as Mock).mockReturnValue({
            data: [
                { global_call_count: 2049, file: '_ID2049.npeviz.zst' },
                { global_call_count: 2049, file: '_ID2049-again.npeviz.zst' },
            ],
            error: null,
        });

        render(
            <TestProviders>
                <PerfTable
                    data={[npeRow(2049)]}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
                <LocationProbe />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('button', { name: 'Launch NPE timeline for Matmul' }));

        expect(screen.getByTestId('location-probe')).toHaveTextContent(`${ROUTES.NPE}/_ID2049.npeviz.zst`);
    });

    it('never matches a zero global call count, which NPE uses as "no value"', () => {
        // `parseInt(...) || -1` maps 0 to -1 deliberately, so a manifest entry of 0
        // must not light up every unnumbered row. Pinned in both directions because
        // the behaviour is easy to "fix" by accident.
        (useGetNPEManifest as Mock).mockReturnValue({
            data: [{ global_call_count: 0, file: '_ID0.npeviz.zst' }],
            error: null,
        });

        renderTable([npeRow(0)]);

        expect(screen.queryByTestId(TEST_IDS.PERF_NPE_LINK)).toBeNull();
    });
});

function LocationProbe() {
    const { pathname } = useLocation();

    return <span data-testid='location-probe'>{pathname}</span>;
}

function SelectedRowProbe() {
    const selected = useAtomValue(selectedPerfRowIdAtom);

    return <span data-testid='selected-row-probe'>{selected === null ? 'null' : String(selected)}</span>;
}

describe('PerfTable high dispatch highlight', () => {
    const DISPATCH_TOOLTIP = `Op with > ${HIGH_DISPATCH_THRESHOLD_US} µs dispatch latency`;

    // Enriched from raw rows so the flag comes from the same path the report uses.
    const dispatchRows = () =>
        enrichRowData(
            [
                makeRawPerfRow({
                    id: '1',
                    op_code: 'LongOp',
                    raw_op_code: 'LongOp',
                    device_time: '500',
                    op_to_op_gap: '1',
                }),
                makeRawPerfRow({
                    id: '2',
                    op_code: 'ShortOp',
                    raw_op_code: 'ShortOp',
                    device_time: '2',
                    op_to_op_gap: '16.5',
                }),
            ],
            [],
            null,
        );

    const rowFor = (opCode: string) => screen.getByText(opCode).closest('tr')!;

    it('marks only the op behind a long op-to-op gap', async () => {
        renderTable(dispatchRows(), { hiliteHighDispatch: true });

        expect(screen.getByRole('columnheader', { name: /Slow/ })).toBeInTheDocument();
        // Blueprint loads the icon's SVG, and with it the <title>, asynchronously.
        expect(await within(rowFor('ShortOp')).findByTitle(DISPATCH_TOOLTIP)).toBeInTheDocument();
        expect(within(rowFor('LongOp')).queryByTitle(DISPATCH_TOOLTIP)).toBeNull();
        expect(screen.getAllByTitle(DISPATCH_TOOLTIP)).toHaveLength(1);
    });

    it('drops the Slow column when the highlight is off', () => {
        renderTable(dispatchRows());

        expect(screen.queryByRole('columnheader', { name: /Slow/ })).toBeNull();
    });
});

describe('PerfTable expected cache hits footer (#2169)', () => {
    const matmulCall = (id: string, hash: string, cacheHit: boolean | null) =>
        makeRawPerfRow({ id, op_code: 'Matmul', raw_op_code: 'Matmul', hash, cache_hit: cacheHit });

    // Footer cells carry no column key, so find this one by the summaries it can show.
    const getCacheHitFooterCell = () => {
        const footer = screen.getByRole('table').querySelector('tfoot')!;
        const cell = Array.from(footer.querySelectorAll('td')).find((td) =>
            /expected cache hits|No cache results recorded|No repeat calls/.test(td.textContent ?? ''),
        );
        expect(cell).toBeDefined();
        return cell!;
    };

    it('excludes unrecorded repeat calls from the hit percentage and reports the excluded count', () => {
        renderTable(
            enrichRowData(
                [
                    matmulCall('1', 'h1', false),
                    matmulCall('2', 'h1', true),
                    matmulCall('3', 'h1', false),
                    matmulCall('4', 'h1', null),
                    matmulCall('5', 'h1', null),
                ],
                [],
                null,
            ),
        );

        const cell = getCacheHitFooterCell();
        expect(cell).toHaveClass('pre-wrap');
        expect(cell.textContent).toBe('50% expected cache hits\n(2 unrecorded excluded)');
    });

    it('reports when all repeat calls have no recorded cache results and ignores hashless placeholders', () => {
        const rows = enrichRowData(
            [
                matmulCall('1', 'h1', false),
                matmulCall('2', 'h1', null),
                matmulCall('3', 'h1', null),
                matmulCall('4', 'h1', null),
            ],
            [],
            null,
        );
        const placeholder = baseRow({
            id: 99,
            raw_op_code: 'Reshape MISSING',
            hash: null,
            cache_hit: null,
            isFirstHashOccurrence: false,
        });

        renderTable([...rows, placeholder]);

        expect(getCacheHitFooterCell().textContent).toBe('No cache results recorded\n(3 unrecorded)');
    });

    it('shows a bare percentage when every repeat call recorded a result', () => {
        renderTable(
            enrichRowData(
                [
                    matmulCall('1', 'h1', false),
                    matmulCall('2', 'h1', true),
                    matmulCall('3', 'h1', true),
                    matmulCall('4', 'h1', true),
                    matmulCall('5', 'h1', false),
                ],
                [],
                null,
            ),
        );

        expect(getCacheHitFooterCell().textContent).toBe('75% expected cache hits');
    });

    it('says there are no repeat calls rather than 0% when every program runs once', () => {
        renderTable(enrichRowData([matmulCall('1', 'h1', false), matmulCall('2', 'h2', true)], [], null));

        expect(getCacheHitFooterCell().textContent).toBe('No repeat calls');
    });

    it('ignores an unrecorded first call', () => {
        renderTable(enrichRowData([matmulCall('1', 'h1', null), matmulCall('2', 'h1', true)], [], null));

        expect(getCacheHitFooterCell().textContent).toBe('100% expected cache hits');
    });

    it('tracks the first call of each hash separately', () => {
        renderTable(
            enrichRowData(
                [
                    matmulCall('1', 'h1', false),
                    matmulCall('2', 'h2', false),
                    matmulCall('3', 'h1', true),
                    matmulCall('4', 'h2', null),
                ],
                [],
                null,
            ),
        );

        expect(getCacheHitFooterCell().textContent).toBe('100% expected cache hits\n(1 unrecorded excluded)');
    });

    it('still counts visible repeats as repeats when their first call is outside the shown rows', () => {
        // First calls are marked over the whole report, so a range or filter that hides one leaves the
        // later rows as repeats, while the footer counts only the rows shown.
        const rows = enrichRowData(
            [matmulCall('1', 'h1', false), matmulCall('2', 'h1', true), matmulCall('3', 'h1', false)],
            [],
            null,
        );

        renderTable(rows.slice(1));

        expect(getCacheHitFooterCell().textContent).toBe('50% expected cache hits');
    });
});
