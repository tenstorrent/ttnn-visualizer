// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Layout } from 'plotly.js';
import { firePlotClick, getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import PerfOpCountVsRuntimeChart from '../src/components/performance/PerfOpCountVsRuntimeChart';
import { enrichRowData } from '../src/functions/enrichPerfRowData';
import { MarkerColours } from '../src/definitions/PerfTable';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { OpType } from '../src/definitions/Performance';
import { getPerfChartLayout } from '../src/definitions/PlotConfigurations';
import { TEST_IDS } from '../src/definitions/TestIds';
import {
    OpCountVsRuntimeColumn,
    PERF_CHART_LABELS,
    PerfChartId,
    getPerfChartOpCodePickerName,
} from '../src/definitions/PerformanceCharts';
import { TestProviders } from './helpers/TestProviders';
import {
    TORCH_HOST_OP_CODE,
    makeRawHostOpRow,
    makeRawMatmulAndHostOpRows,
    makeRawPerfRow,
} from './helpers/perfRowFixtures';

const PICKER_NAME = getPerfChartOpCodePickerName(PERF_CHART_LABELS[PerfChartId.OpCountVsRuntime]);

const matmulMarker = { opCode: 'Matmul', colour: MarkerColours[0] };
const convMarker = { opCode: 'Conv2d', colour: MarkerColours[1] };
const hostMarker = { opCode: TORCH_HOST_OP_CODE, colour: MarkerColours[2] };

const row = (rawOpCode: string): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        op_code: rawOpCode,
        raw_op_code: rawOpCode,
        device_time: 10,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
        id: 1,
    }) as unknown as TypedPerfTableRow;

const openOpCodePicker = () => fireEvent.click(screen.getByRole('button', { name: PICKER_NAME }));

const getPickerOptionText = async () => (await screen.findAllByRole('option')).map((option) => option.textContent);

const queryOpCodePicker = () => screen.queryByRole('button', { name: PICKER_NAME });

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

describe('PerfOpCountVsRuntimeChart', () => {
    it('builds bar traces with flat string customdata per point', () => {
        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row('Matmul'), row('Conv2d')]]}
                    selectedOpCodes={[matmulMarker, convMarker]}
                    onOpCodeClick={vi.fn()}
                />
            </TestProviders>,
        );

        const traces = getPlotInstances()[0]?.data as { customdata?: unknown }[] | undefined;
        expect(traces?.length).toBeGreaterThan(0);

        for (const trace of traces ?? []) {
            expect(trace.customdata).toEqual(expect.arrayContaining([expect.any(String)]));
            expect(trace.customdata).toHaveLength(1);
            expect(['Matmul', 'Conv2d']).toContain((trace.customdata as string[])[0]);
        }
    });

    it('shows an op code spelt as a template field or markup as written', () => {
        const opCode = '%{data.name}<b>Matmul</b>';

        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row(opCode)]]}
                    selectedOpCodes={[{ opCode, colour: MarkerColours[0] }]}
                    onOpCodeClick={vi.fn()}
                />
            </TestProviders>,
        );

        const traces = getPlotInstances()[0]?.data as { customdata?: string[]; hovertemplate?: string }[];
        expect(traces.length).toBeGreaterThan(0);

        for (const trace of traces) {
            expect(trace.hovertemplate).toBe('%&#123;data.name}&lt;b&gt;Matmul&lt;/b&gt;<br />%{y:.1%}');
            // The click handler filters by this, so it stays the op code itself.
            expect(trace.customdata).toEqual([opCode]);
        }
    });

    it('calls onOpCodeClick with customdata from a bar segment click', () => {
        const onOpCodeClick = vi.fn();

        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row('Matmul'), row('Conv2d')]]}
                    selectedOpCodes={[matmulMarker, convMarker]}
                    onOpCodeClick={onOpCodeClick}
                />
            </TestProviders>,
        );

        firePlotClick({ points: [{ customdata: 'Matmul' }] } as never);

        expect(onOpCodeClick).toHaveBeenCalledWith('Matmul');
    });

    it('does not call onOpCodeClick when customdata is missing', () => {
        const onOpCodeClick = vi.fn();

        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row('Matmul')]]}
                    selectedOpCodes={[matmulMarker]}
                    onOpCodeClick={onOpCodeClick}
                />
            </TestProviders>,
        );

        firePlotClick({ points: [{}] } as never);

        expect(onOpCodeClick).not.toHaveBeenCalled();
    });

    it('does not wire plot onClick or show the hint when onOpCodeClick is omitted', () => {
        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row('Matmul')]]}
                    selectedOpCodes={[matmulMarker]}
                />
            </TestProviders>,
        );

        expect(screen.queryAllByTestId(TEST_IDS.PERF_CHART_HINT)).toHaveLength(0);
        expect(getPlotInstances()[0]?.onClick).toBeUndefined();
        expect(queryOpCodePicker()).not.toBeInTheDocument();
    });

    it('leaves out the controls row when none of the selected op codes is plotted', () => {
        const { container } = render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row('Matmul')]]}
                    selectedOpCodes={[convMarker]}
                    onOpCodeClick={vi.fn()}
                />
            </TestProviders>,
        );

        expect(container.querySelector('.perf-chart-controls')).not.toBeInTheDocument();
    });

    // Only the selected op codes are plotted, so only they can be clicked, and the picker offers no more
    it('offers the plotted op codes in a picker that filters like a bar click', async () => {
        const onOpCodeClick = vi.fn();

        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row('Matmul'), row('Conv2d'), row('Softmax')]]}
                    selectedOpCodes={[matmulMarker, convMarker]}
                    onOpCodeClick={onOpCodeClick}
                />
            </TestProviders>,
        );

        openOpCodePicker();

        expect(await getPickerOptionText()).toEqual(['Matmul', 'Conv2d']);

        const [, conv] = screen.getAllByRole('option');
        fireEvent.click(within(conv).getByText('Conv2d'));

        expect(onOpCodeClick.mock.calls).toEqual([['Conv2d']]);
    });

    it("plots each selected op code's share of ops and of device time per dataset", () => {
        const withTime = (rawOpCode: string | null, deviceTime: number) =>
            ({ ...row(rawOpCode as string), raw_op_code: rawOpCode, device_time: deviceTime }) as TypedPerfTableRow;

        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[
                        // A row with no op code still counts towards the denominators.
                        [withTime('Matmul', 10), withTime('Matmul', 30), withTime('Conv2d', 20), withTime(null, 40)],
                        [withTime('Conv2d', 10), withTime('Softmax', 30)],
                    ]}
                    selectedOpCodes={[matmulMarker, convMarker]}
                />
            </TestProviders>,
        );

        const traces = getPlotInstances()[0]?.data as {
            customdata: string[];
            y: number[];
            marker: { color: string };
        }[];

        // Op count traces for each dataset, then device time traces for each dataset; Softmax is not selected.
        expect(traces.map((trace) => [trace.customdata[0], trace.y[0]])).toEqual([
            ['Matmul', 0.5],
            ['Conv2d', 0.25],
            ['Matmul', 0],
            ['Conv2d', 0.5],
            ['Matmul', 0.4],
            ['Conv2d', 0.2],
            ['Matmul', 0],
            ['Conv2d', 0.25],
        ]);
        expect(traces.map((trace) => trace.marker.color)).toEqual(
            [
                matmulMarker,
                convMarker,
                matmulMarker,
                convMarker,
                matmulMarker,
                convMarker,
                matmulMarker,
                convMarker,
            ].map((marker) => marker.colour),
        );
    });

    // Built through enrichRowData, so the host op's blank cell reaches the chart as the app reads it.
    it('keeps the Device Time % shares when a host op has no device time (#2523)', () => {
        const rows = enrichRowData(makeRawMatmulAndHostOpRows('10'), [], null);

        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[rows]}
                    selectedOpCodes={[matmulMarker, hostMarker]}
                />
            </TestProviders>,
        );

        const traces = getPlotInstances()[0]?.data as { customdata: string[]; y: number[] }[];

        // Op count traces, then device time traces.
        expect(traces.map((trace) => [trace.customdata[0], trace.y[0]])).toEqual([
            ['Matmul', 0.5],
            [TORCH_HOST_OP_CODE, 0.5],
            ['Matmul', 1],
            [TORCH_HOST_OP_CODE, 0],
        ]);
    });

    it('reads every Device Time % share as 0 when a dataset has no device time', () => {
        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[enrichRowData([makeRawHostOpRow()], [], null)]}
                    selectedOpCodes={[hostMarker]}
                />
            </TestProviders>,
        );

        const traces = getPlotInstances()[0]?.data as { y: number[] }[];

        // The op count trace, then the device time trace.
        expect(traces.map((trace) => trace.y[0])).toEqual([1, 0]);
    });

    it("divides each report's Device Time % by its own total when the comparison has a host op", () => {
        const conv = makeRawPerfRow({ id: '2', op_code: 'Conv2d', raw_op_code: 'Conv2d', device_time: '30' });

        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[
                        enrichRowData([makeRawPerfRow({ device_time: '10' }), conv], [], null),
                        enrichRowData(makeRawMatmulAndHostOpRows('20'), [], null),
                    ]}
                    selectedOpCodes={[matmulMarker, hostMarker]}
                />
            </TestProviders>,
        );

        const traces = getPlotInstances()[0]?.data as { x: string[]; customdata: string[]; y: number[] }[];
        const deviceTimeShares = traces
            .filter((trace) => trace.x[0].startsWith(OpCountVsRuntimeColumn.DeviceTime))
            .map((trace) => [trace.x[0], trace.customdata[0], trace.y[0]]);
        const deviceTimeColumn = (report: number) => `${OpCountVsRuntimeColumn.DeviceTime} (${report})`;

        // Conv2d isn't selected, but its 30 is in the first report's total.
        expect(deviceTimeShares).toEqual([
            [deviceTimeColumn(1), 'Matmul', 0.25],
            [deviceTimeColumn(1), TORCH_HOST_OP_CODE, 0],
            [deviceTimeColumn(2), 'Matmul', 1],
            [deviceTimeColumn(2), TORCH_HOST_OP_CODE, 0],
        ]);
    });

    it('uses the shared chart layout margins rather than a zero margin override', () => {
        render(
            <TestProviders>
                <PerfOpCountVsRuntimeChart
                    datasets={[[row('Matmul')]]}
                    selectedOpCodes={[matmulMarker]}
                />
            </TestProviders>,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout?.margin).toEqual(getPerfChartLayout().margin);
    });
});
