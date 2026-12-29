// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { AxiosError } from 'axios';
import { useSetAtom } from 'jotai';
import '@testing-library/jest-dom/vitest';
import type { PlotData, PlotMouseEvent } from 'plotly.js';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AllocationSizes from '../src/components/buffer-summary/AllocationSizes';
import {
    ALLOCATION_SIZE_FILTER_HINT,
    ALLOCATION_SIZE_HISTOGRAM_HEIGHT,
    AllocationKind,
    UNSELECTED_BUCKET_OPACITY,
} from '../src/definitions/AllocationSizes';
import { TEST_IDS } from '../src/definitions/TestIds';
import { useOperationRecords } from '../src/hooks/useAPI';
import { useAllocationSizes } from '../src/hooks/useAllocationSizes';
import { Allocation } from '../src/model/AllocationSizes';
import { ReportFolder } from '../src/definitions/Reports';
import { activeProfilerReportAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';
import { makeAllocation as allocation } from './helpers/allocationFixtures';

interface PlotProps {
    data: Partial<PlotData>[];
    style: { height?: number };
    layout: { shapes?: { x1?: number }[]; annotations?: { text?: string }[] };
    onClick: (event: Readonly<PlotMouseEvent>) => void;
}

const { plotProps, MOCK_TEST_IDS } = vi.hoisted(() => ({
    plotProps: { current: null as PlotProps | null },
    MOCK_TEST_IDS: { PLOT: 'mock-plot', ROWS: 'mock-rows' },
}));

vi.mock('../src/hooks/useAllocationSizes', () => ({ useAllocationSizes: vi.fn() }));
vi.mock('../src/hooks/useAPI', () => ({ useOperationRecords: vi.fn() }));
// Plotly needs a real layout engine; one button per column stands in for clicking a bar.
vi.mock('../src/libs/PlotComponent', () => ({
    default: (props: PlotProps) => {
        plotProps.current = props;

        return (
            <div data-testid={MOCK_TEST_IDS.PLOT}>
                {(props.data[0]?.x as string[]).map((label, index) => (
                    <button
                        key={label}
                        type='button'
                        onClick={() => props.onClick({ points: [{ pointIndex: index }] } as unknown as PlotMouseEvent)}
                    >
                        {`column ${label}`}
                    </button>
                ))}
            </div>
        );
    },
}));
// Blueprint's table virtualises to nothing in jsdom; the rows it is handed are what matters here.
vi.mock('../src/components/buffer-summary/AllocationTable', () => ({
    default: ({ allocations }: { allocations: Allocation[] }) => (
        <ul data-testid={MOCK_TEST_IDS.ROWS}>
            {allocations.map((row) => (
                <li key={`${row.kind}:${row.address}:${row.firstOperationId}`}>{`${row.kind} ${row.size}`}</li>
            ))}
        </ul>
    ),
}));

const ALLOCATIONS: Allocation[] = [
    allocation({ kind: AllocationKind.L1_SMALL, address: 10, size: 16, tensorId: 3 }),
    allocation({ kind: AllocationKind.CIRCULAR_BUFFER, address: 20, size: 24, firstOperationId: 2 }),
    allocation({ kind: AllocationKind.L1, address: 30, size: 2048 }),
    allocation({ kind: AllocationKind.DRAM, address: 40, size: 3000 }),
    allocation({ kind: AllocationKind.DRAM, address: 50, size: 4096 }),
];

const mockAllocationSizes = (state: Partial<ReturnType<typeof useAllocationSizes>> = {}) =>
    vi.mocked(useAllocationSizes).mockReturnValue({
        allocations: ALLOCATIONS,
        isLoading: false,
        error: null,
        ...state,
    });

const tree = (hasReport = true) => (
    <TestProviders
        initialAtomValues={
            hasReport ? [[activeProfilerReportAtom, { path: 'testPath', reportName: 'test' } as ReportFolder]] : []
        }
    >
        <ReportSwitcher />
        <AllocationSizes />
    </TestProviders>
);

const mount = (state: Partial<ReturnType<typeof useAllocationSizes>> = {}, hasReport = true) => {
    mockAllocationSizes(state);
    vi.mocked(useOperationRecords).mockReturnValue({
        data: [
            { id: 1, name: 'ttnn.to_device', operationFileIdentifier: '' },
            { id: 2, name: 'ttnn.conv2d<float>', operationFileIdentifier: 'model.py:12' },
        ],
    } as never);

    return render(tree(hasReport));
};

function ReportSwitcher() {
    const setActiveReport = useSetAtom(activeProfilerReportAtom);

    return (
        <>
            <button
                type='button'
                onClick={() => setActiveReport({ path: 'otherPath', reportName: 'other' } as ReportFolder)}
            >
                open other report
            </button>
            <button
                type='button'
                onClick={() => setActiveReport({ path: 'testPath', reportName: 'test' } as ReportFolder)}
            >
                open first report
            </button>
        </>
    );
}

const listedRows = () => within(screen.getByTestId(MOCK_TEST_IDS.ROWS)).queryAllByRole('listitem');
const sizePicker = () => screen.getByRole('combobox', { name: 'Allocation size' });
const clearButton = () => screen.getByRole('button', { name: 'Clear size filter' });

describe('AllocationSizes', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        plotProps.current = null;
    });
    afterEach(cleanup);

    it('leads with the count and the share under 1 KiB', () => {
        mount();

        expect(screen.getByText(/allocations over the run/)).toHaveTextContent(
            '5 allocations over the run, 2 (40.0%) under 1 KiB',
        );
    });

    it('stacks only the kinds the report has, leaving zero-height segments out', () => {
        mount({ allocations: ALLOCATIONS.filter(({ kind }) => kind !== AllocationKind.CIRCULAR_BUFFER) });

        const traces = plotProps.current?.data ?? [];

        expect(traces.map(({ name }) => name)).toEqual(['L1', 'L1 Small', 'DRAM']);
        expect(traces.find(({ name }) => name === 'DRAM')?.y).toEqual([null, null, null, null, null, null, null, 1, 1]);
    });

    it('sizes the chart itself, since Plotly collapses an unsized container when a selection redraws it', () => {
        mount();

        expect(plotProps.current?.style.height).toBe(ALLOCATION_SIZE_HISTOGRAM_HEIGHT);
    });

    it('bands the columns under 1 KiB', () => {
        mount();

        // Buckets run 16 B to 4 KiB, nine columns, and the six from 16 B to 512 B are under 1 KiB.
        expect(plotProps.current?.layout.shapes).toHaveLength(1);
        expect(plotProps.current?.layout.shapes?.[0].x1).toBeCloseTo(6 / 9);
        expect(plotProps.current?.layout.annotations?.[0].text).toBe('Under 1 KiB');
    });

    it('draws no band when nothing is under 1 KiB', () => {
        mount({ allocations: ALLOCATIONS.filter(({ size }) => size >= 1024) });

        expect(plotProps.current?.layout.shapes).toEqual([]);
        expect(plotProps.current?.layout.annotations).toEqual([]);
    });

    it('bands the whole chart when everything is under 1 KiB', () => {
        mount({ allocations: ALLOCATIONS.filter(({ size }) => size < 1024) });

        expect(plotProps.current?.layout.shapes?.[0].x1).toBe(1);
    });

    it('says the columns can be clicked', () => {
        mount();

        expect(screen.getByText(ALLOCATION_SIZE_FILTER_HINT)).toBeInTheDocument();
    });

    it('names sample tensors in the hover, escaping what Plotly would read as markup', () => {
        mount();

        const cb = plotProps.current?.data.find(({ name }) => name === 'Circular buffer');
        const samples = (cb?.customdata as unknown as string[][]).map((entry) => entry[2]);

        expect(samples).toContain('CB · 2 ttnn.conv2d&lt;float&gt; (model.py:12)');
        expect(cb?.customdata?.[0]).toEqual(['16 B – 32 B', 2, 'CB · 2 ttnn.conv2d&lt;float&gt; (model.py:12)']);
    });

    it('says a CB size is per core and a buffer size per bank', () => {
        mount();

        const hoverOf = (name: string) => plotProps.current?.data.find((trace) => trace.name === name)?.hovertemplate;

        expect(hoverOf('Circular buffer')).toContain('per core');
        expect(hoverOf('DRAM')).toContain('per bank');
    });

    it('lists only the clicked column, and lists everything again on a second click', () => {
        mount();

        expect(listedRows()).toHaveLength(5);

        fireEvent.click(screen.getByRole('button', { name: 'column 2 KiB' }));

        expect(listedRows().map((row) => row.textContent)).toEqual(['L1 2048', 'DRAM 3000']);
        expect(screen.getByTestId(TEST_IDS.ALLOCATION_SIZE_COUNT)).toHaveTextContent('Showing 2 of 5 allocations');
        expect(sizePicker()).toHaveValue('11');
        expect(plotProps.current?.data[0].marker?.opacity).toContain(UNSELECTED_BUCKET_OPACITY);

        fireEvent.click(screen.getByRole('button', { name: 'column 2 KiB' }));

        expect(listedRows()).toHaveLength(5);
        expect(plotProps.current?.data[0].marker?.opacity).toBe(1);
    });

    it('drops the filter when another report opens, even one with the same bucket', () => {
        mount();

        fireEvent.click(screen.getByRole('button', { name: 'column 2 KiB' }));
        expect(listedRows()).toHaveLength(2);

        fireEvent.click(screen.getByRole('button', { name: 'open other report' }));
        expect(listedRows()).toHaveLength(5);
        expect(sizePicker()).toHaveValue('');
    });

    it('keeps the filter dropped on a return to the report that set it', () => {
        mount();

        fireEvent.click(screen.getByRole('button', { name: 'column 2 KiB' }));
        fireEvent.click(screen.getByRole('button', { name: 'open other report' }));
        fireEvent.click(screen.getByRole('button', { name: 'open first report' }));

        expect(listedRows()).toHaveLength(5);
        expect(sizePicker()).toHaveValue('');
    });

    it('falls back to all sizes when the selected bucket is no longer drawn', () => {
        const { rerender } = mount();

        fireEvent.click(screen.getByRole('button', { name: 'column 4 KiB' }));
        expect(listedRows()).toHaveLength(1);

        mockAllocationSizes({ allocations: ALLOCATIONS.filter(({ size }) => size < 4096) });
        rerender(tree());

        expect(listedRows()).toHaveLength(4);
        expect(sizePicker()).toHaveValue('');
        expect(clearButton()).toBeDisabled();
    });

    it('ignores a click on an empty column', () => {
        mount();

        fireEvent.click(screen.getByRole('button', { name: 'column 64 B' }));

        expect(listedRows()).toHaveLength(5);
    });

    it('ignores a click that lands on no column', () => {
        mount();

        act(() => plotProps.current?.onClick({ points: [] } as unknown as PlotMouseEvent));

        expect(listedRows()).toHaveLength(5);
    });

    it('clears the filter from its own control', () => {
        mount();

        expect(clearButton()).toBeDisabled();

        fireEvent.click(screen.getByRole('button', { name: 'column 16 B' }));
        expect(listedRows()).toHaveLength(2);
        expect(clearButton()).toBeEnabled();

        fireEvent.click(clearButton());
        expect(listedRows()).toHaveLength(5);
        expect(clearButton()).toBeDisabled();
    });

    it('switches addresses to hex from its own toggle', () => {
        mount();

        const hex = screen.getByRole('checkbox', { name: 'Use Hex' });

        expect(hex).not.toBeChecked();

        fireEvent.click(hex);
        expect(hex).toBeChecked();
    });

    it('filters from the size picker too, which offers no empty bucket', () => {
        mount();

        const picker = sizePicker();

        expect(within(picker).getByRole('option', { name: '64 B – 128 B (0)' })).toBeDisabled();

        fireEvent.change(picker, { target: { value: '12' } });
        expect(listedRows().map((row) => row.textContent)).toEqual(['DRAM 4096']);

        fireEvent.change(picker, { target: { value: '' } });
        expect(listedRows()).toHaveLength(5);
    });

    it("shows the backend's reason when a query fails with one", () => {
        mount({
            error: new AxiosError('Request failed with status code 500', '500', undefined, undefined, {
                data: { error: 'Buffers table is missing' },
                status: 500,
            } as never),
            allocations: null,
        });

        expect(screen.getByText(/Buffers table is missing/)).toBeInTheDocument();
        expect(screen.queryByText(/status code 500/)).not.toBeInTheDocument();
    });

    it('says a query failed rather than that the report has no allocations', () => {
        mount({
            error: new AxiosError('Invalid response: data is invalid or too large to render.'),
            allocations: null,
        });

        expect(screen.getByText('Could not count allocations')).toBeInTheDocument();
        expect(screen.getByText(/too large to render/)).toBeInTheDocument();
        expect(screen.queryByText(/records no allocations/)).not.toBeInTheDocument();
    });

    it('waits for every query before counting', () => {
        const { container } = mount({ isLoading: true, allocations: null });

        expect(container.querySelector('.loading-spinner')).toBeInTheDocument();
        expect(screen.queryByTestId(MOCK_TEST_IDS.PLOT)).not.toBeInTheDocument();
    });

    it('asks for a report when none is open', () => {
        mount({ allocations: null }, false);

        expect(screen.getByText(/select a memory report/i)).toBeInTheDocument();
    });

    it('says so when the report records no allocations', () => {
        mount({ allocations: [] });

        expect(screen.getByText('This report records no allocations.')).toBeInTheDocument();
    });
});
