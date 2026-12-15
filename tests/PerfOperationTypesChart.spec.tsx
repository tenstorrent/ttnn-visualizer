// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import type { Layout } from 'plotly.js';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { firePlotClick, getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import PerfOperationTypesChart from '../src/components/performance/PerfOperationTypesChart';
import { MarkerColours } from '../src/definitions/PerfTable';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { OpType } from '../src/definitions/Performance';
import { PerfPieChartLayout } from '../src/definitions/PlotConfigurations';
import { TEST_IDS } from '../src/definitions/TestIds';
import { PERF_CHART_LABELS, PerfChartId, getPerfChartOpCodePickerName } from '../src/definitions/PerformanceCharts';
import { TestProviders } from './helpers/TestProviders';

// Each pie names its report, so the pickers on a comparison view can be told apart
const PICKER_NAME = getPerfChartOpCodePickerName(`${PERF_CHART_LABELS[PerfChartId.OperationTypes]} (active-report)`);

const matmulMarker = { opCode: 'Matmul', colour: MarkerColours[0] };
const convMarker = { opCode: 'Conv2d', colour: MarkerColours[1] };

const row = (rawOpCode: string, id: number): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        op_code: rawOpCode,
        raw_op_code: rawOpCode,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
        id,
    }) as unknown as TypedPerfTableRow;

const openOpCodePicker = () => fireEvent.click(screen.getByRole('button', { name: PICKER_NAME }));

const getPickerOptionText = async () => (await screen.findAllByRole('option')).map((option) => option.textContent);

const queryOpCodePicker = () => screen.queryByRole('button', { name: PICKER_NAME });

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

describe('PerfOperationTypesChart', () => {
    it('leaves out the controls row when the pie has no op codes', () => {
        const { container } = render(
            <TestProviders>
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={[]}
                    opCodes={[matmulMarker]}
                    onOpCodeClick={vi.fn()}
                />
            </TestProviders>,
        );

        expect(container.querySelector('.perf-chart-controls')).not.toBeInTheDocument();
    });

    it('builds the pie trace with flat string customdata per slice', () => {
        render(
            <TestProviders>
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={[row('Matmul', 1), row('Conv2d', 2)]}
                    opCodes={[matmulMarker, convMarker]}
                    onOpCodeClick={vi.fn()}
                />
            </TestProviders>,
        );

        const plotData = getPlotInstances()[0]?.data as { customdata?: unknown }[] | undefined;
        const pie = plotData?.[0];
        expect(Array.isArray(pie?.customdata)).toBe(true);
        expect(pie?.customdata).toEqual(['Matmul', 'Conv2d']);
        expect((pie?.customdata as unknown[]).every((value) => typeof value === 'string')).toBe(true);
    });

    it('counts rows per op code, in order of first appearance, coloured by marker', () => {
        render(
            <TestProviders>
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={[row('Conv2d', 1), row('Matmul', 2), row('Conv2d', 3), row('', 4), row('Conv2d', 5)]}
                    opCodes={[matmulMarker, convMarker]}
                />
            </TestProviders>,
        );

        const pie = (
            getPlotInstances()[0]?.data as { labels: string[]; values: number[]; marker: { colors: string[] } }[]
        )[0];

        expect(pie.labels).toEqual(['Conv2d', 'Matmul']);
        expect(pie.values).toEqual([3, 1]);
        expect(pie.marker.colors).toEqual([convMarker.colour, matmulMarker.colour]);
    });

    it('passes the pie layout override without Cartesian axes', () => {
        render(
            <TestProviders>
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={[row('Matmul', 1)]}
                    opCodes={[matmulMarker]}
                />
            </TestProviders>,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout).toEqual(PerfPieChartLayout);
        expect(plotLayout).not.toBe(PerfPieChartLayout);
        expect(plotLayout?.margin).not.toBe(PerfPieChartLayout.margin);
        expect(plotLayout?.xaxis).toBeUndefined();
        expect(plotLayout?.yaxis).toBeUndefined();
    });

    it('calls onOpCodeClick when a pie slice is clicked', () => {
        const onOpCodeClick = vi.fn();

        render(
            <TestProviders>
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={[row('Matmul', 1), row('Conv2d', 2)]}
                    opCodes={[matmulMarker, convMarker]}
                    onOpCodeClick={onOpCodeClick}
                />
            </TestProviders>,
        );

        firePlotClick({ points: [{ customdata: 'Conv2d', label: 'Conv2d' }] } as never);

        expect(onOpCodeClick).toHaveBeenCalledWith('Conv2d');
        expect(screen.getAllByTestId(TEST_IDS.PERF_CHART_HINT).length).toBeGreaterThan(0);
    });

    it('wires separate chart instances for active and comparison data', () => {
        const onOpCodeClick = vi.fn();

        render(
            <TestProviders>
                <div>
                    <PerfOperationTypesChart
                        reportTitle='active-report'
                        data={[row('Matmul', 1)]}
                        opCodes={[matmulMarker, convMarker]}
                        onOpCodeClick={onOpCodeClick}
                    />
                    <PerfOperationTypesChart
                        reportTitle='comparison-report'
                        data={[row('Conv2d', 2)]}
                        opCodes={[matmulMarker, convMarker]}
                        onOpCodeClick={onOpCodeClick}
                    />
                </div>
            </TestProviders>,
        );

        expect(getPlotInstances()).toHaveLength(2);

        const [activeLayout, comparisonLayout] = getPlotInstances().map(
            (instance) => instance?.layout as Partial<Layout> | undefined,
        );
        expect(activeLayout).toEqual(PerfPieChartLayout);
        expect(comparisonLayout).toEqual(PerfPieChartLayout);
        expect(activeLayout).not.toBe(PerfPieChartLayout);
        expect(comparisonLayout).not.toBe(PerfPieChartLayout);
        expect(activeLayout).not.toBe(comparisonLayout);
        expect(activeLayout?.margin).not.toBe(comparisonLayout?.margin);

        const comparisonOnClick = getPlotInstances()[1]?.onClick as
            | ((event: { points: { customdata: string }[] }) => void)
            | undefined;
        comparisonOnClick?.({ points: [{ customdata: 'Conv2d' }] });

        expect(onOpCodeClick).toHaveBeenCalledWith('Conv2d');
    });

    it('does not wire plot onClick or show the hint when onOpCodeClick is omitted', () => {
        render(
            <TestProviders>
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={[row('Matmul', 1)]}
                    opCodes={[matmulMarker, convMarker]}
                />
            </TestProviders>,
        );

        expect(screen.queryAllByTestId(TEST_IDS.PERF_CHART_HINT)).toHaveLength(0);
        expect(getPlotInstances()[0]?.onClick).toBeUndefined();
        expect(queryOpCodePicker()).not.toBeInTheDocument();
    });

    it('offers each sliced op code in a picker that filters like a slice click', async () => {
        const onOpCodeClick = vi.fn();

        render(
            <TestProviders>
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={[row('Matmul', 1), row('Conv2d', 2), row('Matmul', 3)]}
                    opCodes={[matmulMarker, convMarker]}
                    onOpCodeClick={onOpCodeClick}
                />
            </TestProviders>,
        );

        openOpCodePicker();

        const labels = (getPlotInstances()[0]?.data as { labels?: string[] }[])[0]?.labels;
        expect(await getPickerOptionText()).toEqual(labels);

        const [matmul] = screen.getAllByRole('option');
        fireEvent.click(within(matmul).getByText('Matmul'));

        expect(onOpCodeClick.mock.calls).toEqual([['Matmul']]);
    });
});
