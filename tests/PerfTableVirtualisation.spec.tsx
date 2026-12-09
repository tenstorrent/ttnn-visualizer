// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Runs the real virtualiser, unlike the other perf table specs, so it says how many rows mount.

import '@testing-library/jest-dom/vitest';
import { Classes } from '@blueprintjs/core';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { type ComponentProps } from 'react';
import { Mock, afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import PerfTable from '../src/components/performance/PerfTable';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { OpType, PERF_TABLE_OVERSCAN } from '../src/definitions/Performance';
import { TEST_IDS } from '../src/definitions/TestIds';
import { formatCell } from '../src/functions/perfFunctions';
import SortableHeaderLabel from '../src/components/performance/SortableHeaderLabel';
import {
    useGetNPEManifest,
    useOpToPerfIdFiltered,
    useOperationHardwareCounters,
    useOperationSummaries,
    usePerfMeta,
} from '../src/hooks/useAPI';
import { DEFAULT_MAX_CORES } from '../src/functions/getCoreCount';
import { TestProviders } from './helpers/TestProviders';
import { MATMUL } from './helpers/hardwareCounterFixtures';
import { openPopover } from './helpers/testForPortal';

vi.mock('../src/functions/recordEvent', () => ({ default: vi.fn() }));

vi.mock('../src/hooks/useAPI.tsx', () => ({
    useGetNPEManifest: vi.fn(),
    useOpToPerfIdFiltered: vi.fn(),
    useOperationHardwareCounters: vi.fn(),
    useOperationSummaries: vi.fn(),
    useOperationDetailQuery: vi.fn(() => ({ data: undefined })),
    usePerfMeta: vi.fn(),
}));

// Counts cell renders, so a test can tell which rows re-rendered.
vi.mock('../src/functions/perfFunctions', async (importOriginal) => {
    const original = await importOriginal<typeof import('../src/functions/perfFunctions')>();

    return { ...original, formatCell: vi.fn(original.formatCell) };
});

// Counts header renders, so a test can tell whether a scroll re-rendered more than the body.
vi.mock('../src/components/performance/SortableHeaderLabel', async (importOriginal) => {
    const original = await importOriginal<typeof import('../src/components/performance/SortableHeaderLabel')>();

    return { default: vi.fn(original.default) };
});

const ROW_COUNT = 1_000;
const VIEWPORT_HEIGHT = 600;
const ROW_HEIGHT = 30;

const makeRow = (id: number): TypedPerfTableRow =>
    ({
        id,
        op: id,
        raw_op_code: 'Matmul',
        op_code: 'Matmul',
        op_type: OpType.DEVICE_OP,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
    }) as unknown as TypedPerfTableRow;

const ROWS = Array.from({ length: ROW_COUNT }, (_, index) => makeRow(index + 1));

// jsdom lays nothing out: give the scroll box a viewport and every row a height, which is
// what virtual-core reads (`clientHeight` for the box, `offsetHeight` for measured rows).
const restoreLayout: (() => void)[] = [];

beforeAll(() => {
    for (const [property, value] of [
        ['clientHeight', VIEWPORT_HEIGHT],
        ['offsetHeight', ROW_HEIGHT],
    ] as const) {
        const descriptor = Object.getOwnPropertyDescriptor(HTMLElement.prototype, property);
        Object.defineProperty(HTMLElement.prototype, property, { configurable: true, get: () => value });
        // jsdom defines some of these on `Element.prototype`: dropping the override restores those.
        restoreLayout.push(() =>
            descriptor
                ? Object.defineProperty(HTMLElement.prototype, property, descriptor)
                : Reflect.deleteProperty(HTMLElement.prototype, property),
        );
    }
});

afterAll(() => restoreLayout.forEach((restore) => restore()));

afterEach(cleanup);

beforeEach(() => {
    (formatCell as Mock).mockClear();
    (useGetNPEManifest as Mock).mockReturnValue({ data: [], error: null });
    (useOpToPerfIdFiltered as Mock).mockReturnValue(ROWS.map((row) => ({ opId: row.op, perfId: String(row.id) })));
    (useOperationSummaries as Mock).mockReturnValue({ data: [] });
    (usePerfMeta as Mock).mockReturnValue({ data: null, isLoading: false });
    (useOperationHardwareCounters as Mock).mockReturnValue({ data: MATMUL, error: null, isLoading: false });
});

const table = (
    rows: TypedPerfTableRow[] = ROWS,
    hasActiveReportCounters = false,
    tableProps: Partial<ComponentProps<typeof PerfTable>> = {},
) => (
    <TestProviders>
        <PerfTable
            data={rows}
            comparisonData={[]}
            filters={null}
            provideMatmulAdvice={false}
            hiliteHighDispatch={false}
            reportFolderName='unit-test'
            maxCores={DEFAULT_MAX_CORES}
            hasActiveReportCounters={hasActiveReportCounters}
            {...tableProps}
        />
    </TestProviders>
);

const renderTable = (rows: TypedPerfTableRow[] = ROWS, hasActiveReportCounters = false) =>
    render(table(rows, hasActiveReportCounters));

const getDataRows = () => Array.from(document.querySelectorAll('tbody tr:not(.perf-table-spacer)'));

const getSpacerHeights = () =>
    Array.from(document.querySelectorAll<HTMLTableRowElement>('tbody tr.perf-table-spacer'), (spacer) =>
        parseFloat(spacer.querySelector('td')!.style.height),
    );

// The op code is shared, so a row's trigger is told apart by the row it sits in.
const getRowIds = () =>
    getDataRows().map((row) => Number(within(row as HTMLElement).getAllByRole('cell')[1].textContent));

const scrollTo = (scrollTop: number) => {
    const region = screen.getByRole('region', { name: 'Performance table' });

    act(() => {
        region.scrollTop = scrollTop;
        fireEvent.scroll(region);
    });
};

const countersTriggerAt = (position: number) =>
    within(getDataRows()[position] as HTMLElement).getByTestId(TEST_IDS.PERF_HARDWARE_COUNTER_TRIGGER);

const selectRow = (position: number) =>
    fireEvent.click(
        within(getDataRows()[position] as HTMLElement).getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON),
    );

describe('PerfTable virtualisation', () => {
    it('mounts only the rows in and near the viewport', () => {
        renderTable();

        const dataRows = getDataRows();
        const maxRenderedRows = Math.ceil(VIEWPORT_HEIGHT / ROW_HEIGHT) + 2 * PERF_TABLE_OVERSCAN;

        expect(dataRows.length).toBeGreaterThan(0);
        expect(dataRows.length).toBeLessThanOrEqual(maxRenderedRows);

        const spacers = document.querySelectorAll<HTMLTableRowElement>('tbody tr.perf-table-spacer');
        expect(spacers).toHaveLength(1);
        expect(spacers[0].previousElementSibling).not.toBeNull();
        // Rows not yet measured count at their estimated height, a little under ROW_HEIGHT.
        expect(parseFloat(spacers[0].querySelector('td')!.style.height)).toBeGreaterThan(
            (ROW_COUNT - dataRows.length) * ROW_HEIGHT * 0.9,
        );
    });

    it('re-renders only the newly selected row when a row is selected', () => {
        renderTable();

        (formatCell as Mock).mockClear();

        fireEvent.click(screen.getAllByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)[0]);

        const reRenderedRowIds = new Set((formatCell as Mock).mock.calls.map(([row]) => row.id));

        expect(getDataRows()[0]).toHaveClass('is-selected');
        expect(reRenderedRowIds).toEqual(new Set([ROWS[0].id]));
    });

    it('moves a re-render from the old selected row to the new one only', () => {
        renderTable();
        selectRow(0);

        (formatCell as Mock).mockClear();
        selectRow(1);

        const reRenderedRowIds = new Set((formatCell as Mock).mock.calls.map(([row]) => row.id));
        const [firstRow, secondRow] = getDataRows();

        expect(reRenderedRowIds).toEqual(new Set([ROWS[0].id, ROWS[1].id]));
        expect(firstRow).not.toHaveClass('is-selected');
        expect(secondRow).toHaveClass('is-selected');
    });

    it('mounts later rows behind a top spacer when scrolled', () => {
        renderTable();

        scrollTo(ROW_HEIGHT * 500);

        const [topSpacerHeight] = getSpacerHeights();

        expect(getSpacerHeights()).toHaveLength(2);
        expect(topSpacerHeight).toBeGreaterThan(0);
        expect(getRowIds()[0]).toBeGreaterThan(400);
    });

    it('re-renders only the body, not the header, when the window moves', () => {
        renderTable();

        (SortableHeaderLabel as Mock).mockClear();
        (formatCell as Mock).mockClear();
        scrollTo(ROW_HEIGHT * 500);

        expect(formatCell).toHaveBeenCalled();
        expect(SortableHeaderLabel).not.toHaveBeenCalled();
    });

    it('keeps a selected row selected when it scrolls out of view and back', () => {
        renderTable();
        selectRow(0);

        scrollTo(ROW_HEIGHT * 500);
        expect(getRowIds()).not.toContain(ROWS[0].id);

        scrollTo(0);
        expect(getRowIds()[0]).toBe(ROWS[0].id);
        expect(getDataRows()[0]).toHaveClass('is-selected');
    });

    it('keeps the spacer rows out of the accessibility tree', () => {
        renderTable();

        const bodyRows = within(document.querySelector('tbody')!).getAllByRole('row');

        expect(bodyRows).toHaveLength(getDataRows().length);
    });

    it("states the full row count and each mounted row's position", () => {
        renderTable();
        scrollTo(ROW_HEIGHT * 500);

        // The header and footer rows count with the data rows.
        expect(screen.getByRole('table')).toHaveAttribute('aria-rowcount', String(ROW_COUNT + 2));
        expect(document.querySelector('thead tr')).toHaveAttribute('aria-rowindex', '1');
        expect(getDataRows()[0]).toHaveAttribute('aria-rowindex', String(getRowIds()[0] + 1));
        expect(document.querySelector('tfoot tr')).toHaveAttribute('aria-rowindex', String(ROW_COUNT + 2));
    });

    it('keeps the mounted rows, unrendered, when rows after them are dropped', () => {
        const { rerender } = renderTable();
        const [firstRow] = getDataRows();

        (formatCell as Mock).mockClear();
        rerender(
            <TestProviders>
                <PerfTable
                    data={ROWS.slice(0, ROW_COUNT - 100)}
                    comparisonData={[]}
                    filters={null}
                    provideMatmulAdvice={false}
                    hiliteHighDispatch={false}
                    reportFolderName='unit-test'
                    maxCores={DEFAULT_MAX_CORES}
                />
            </TestProviders>,
        );

        expect(getDataRows()[0]).toBe(firstRow);
        expect(formatCell).not.toHaveBeenCalled();
    });

    it('keeps the focused row mounted, in place, while it is scrolled out of view', () => {
        renderTable();
        const trigger = within(getDataRows()[0] as HTMLElement).getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);

        act(() => trigger.focus());
        scrollTo(ROW_HEIGHT * 500);

        const [focusedRow, ...windowRows] = getDataRows();
        const gap = focusedRow.nextElementSibling!;

        expect(document.activeElement).toBe(trigger);
        expect(focusedRow).toHaveAttribute('aria-rowindex', '2');
        // First in the body, then a spacer for the rows between it and the window.
        expect(focusedRow.previousElementSibling).toBeNull();
        expect(gap).toHaveClass('perf-table-spacer');
        expect(gap.nextElementSibling).toBe(windowRows[0]);
        expect(Number(windowRows[0].getAttribute('aria-rowindex'))).toBeGreaterThan(400);
    });

    it('lets the row go once focus leaves the table', () => {
        renderTable();
        const trigger = within(getDataRows()[0] as HTMLElement).getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON);

        act(() => trigger.focus());
        scrollTo(ROW_HEIGHT * 500);
        act(() => trigger.blur());
        scrollTo(ROW_HEIGHT * 520);

        expect(getRowIds()).not.toContain(ROWS[0].id);
    });

    // Its panel takes focus into a portal, outside the row, so the focused-row pin alone would let the row go.
    it('keeps the row whose Counters popover is open mounted, panel and focus with it, while scrolled away', async () => {
        renderTable(ROWS, true);
        const trigger = within(getDataRows()[0] as HTMLElement).getByTestId(TEST_IDS.PERF_HARDWARE_COUNTER_TRIGGER);

        await openPopover(trigger);
        const panel = await screen.findByTestId(TEST_IDS.HARDWARE_COUNTER_PANEL);
        await waitFor(() =>
            expect(panel.closest(`.${Classes.PORTAL}`)).toContainElement(document.activeElement as HTMLElement),
        );

        scrollTo(ROW_HEIGHT * 500);

        expect(getDataRows()[0]).toHaveAttribute('aria-rowindex', '2');
        expect(trigger).toBeInTheDocument();
        expect(trigger).toHaveAttribute('aria-expanded', 'true');
        expect(panel).toBeInTheDocument();
        expect(panel.closest(`.${Classes.PORTAL}`)).toContainElement(document.activeElement as HTMLElement);
    });

    // A synthetic click has no mousedown, so the first panel's outside-click close arrives after the second opens.
    it("keeps the second row's panel pinned when the first row's closes after it opens", async () => {
        renderTable(ROWS, true);
        const firstTrigger = countersTriggerAt(0);
        const secondTrigger = countersTriggerAt(1);

        await openPopover(firstTrigger);
        await openPopover(secondTrigger);
        fireEvent.mouseDown(secondTrigger);
        await waitFor(() => expect(firstTrigger).toHaveAttribute('aria-expanded', 'false'));

        scrollTo(ROW_HEIGHT * 500);

        expect(getDataRows()[0]).toHaveAttribute('aria-rowindex', '3');
        expect(secondTrigger).toBeInTheDocument();
        expect(secondTrigger).toHaveAttribute('aria-expanded', 'true');
        expect(firstTrigger).not.toBeInTheDocument();
    });

    // The open panel takes focus back on the next frame: until then, focus and the panel pin different rows.
    it("keeps a focused row above the window and an open panel's row below it, once each and in order", async () => {
        renderTable(ROWS, true);
        scrollTo(ROW_HEIGHT * 900);
        const panelRowId = getRowIds()[10];
        await openPopover(countersTriggerAt(10));
        scrollTo(0);
        act(() =>
            within(getDataRows()[0] as HTMLElement)
                .getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)
                .focus(),
        );

        scrollTo(ROW_HEIGHT * 500);

        const rowIds = getRowIds();
        const rowIndexes = getDataRows().map((row) => Number(row.getAttribute('aria-rowindex')));

        expect(rowIds[0]).toBe(ROWS[0].id);
        expect(rowIds.at(-1)).toBe(panelRowId);
        expect(rowIds[1]).toBeGreaterThan(400);
        expect(rowIds.at(-2)).toBeLessThan(panelRowId);
        expect(rowIndexes).toEqual([...rowIndexes].sort((a, b) => a - b));
        expect(new Set(rowIndexes).size).toBe(rowIndexes.length);
    });

    it("lets an open panel's row go once a filter has dropped it and brought it back", async () => {
        const { rerender } = renderTable(ROWS, true);

        await openPopover(countersTriggerAt(0));
        rerender(table(ROWS.slice(1), true));
        rerender(table(ROWS, true));
        expect(getRowIds()[0]).toBe(ROWS[0].id);

        scrollTo(ROW_HEIGHT * 500);

        expect(getRowIds()).not.toContain(ROWS[0].id);
    });

    // Sub-rows pair with primary rows by position, so a rebuilt active report can put another op beside the same row.
    it("closes a comparison row's open panel once a rebuilt active report puts another op in its place", async () => {
        const primaryRows = ROWS.slice(0, 100);
        const activeReportRows = Array.from({ length: 100 }, (_, index) => makeRow(ROW_COUNT + index + 1));
        const comparisonTab = (rows: TypedPerfTableRow[]) =>
            table(primaryRows, true, { comparisonData: [rows], activeReportComparisonIndex: 0 });
        const { rerender } = render(comparisonTab(activeReportRows));
        // Position 1 is the first primary row's sub-row.
        const trigger = countersTriggerAt(1);

        await openPopover(trigger);
        await screen.findByTestId(TEST_IDS.HARDWARE_COUNTER_PANEL);

        expect(useOperationHardwareCounters).toHaveBeenLastCalledWith(activeReportRows[0].id);

        rerender(comparisonTab(activeReportRows.slice(1)));

        expect(trigger).not.toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.HARDWARE_COUNTER_PANEL)).toBeNull();
        expect(countersTriggerAt(1)).toHaveAttribute('aria-expanded', 'false');
        expect(useOperationHardwareCounters).not.toHaveBeenCalledWith(activeReportRows[1].id);

        // Nor does the closed panel's old key keep the first sub-row pinned.
        scrollTo(ROW_HEIGHT * 150);

        expect(Number(getDataRows()[0].getAttribute('aria-rowindex'))).toBeGreaterThan(100);
    });

    it('lets the row go once its Counters popover closes', async () => {
        renderTable(ROWS, true);
        const trigger = within(getDataRows()[0] as HTMLElement).getByTestId(TEST_IDS.PERF_HARDWARE_COUNTER_TRIGGER);

        await openPopover(trigger);
        fireEvent.mouseDown(document.body);
        await waitFor(() => expect(trigger).toHaveAttribute('aria-expanded', 'false'));
        scrollTo(ROW_HEIGHT * 500);

        expect(getRowIds()).not.toContain(ROWS[0].id);
    });
});
