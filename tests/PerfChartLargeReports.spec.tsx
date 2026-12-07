// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import type { Layout, PlotData } from 'plotly.js';
import { ReactElement } from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import PerfCoreCountUtilizationChart from '../src/components/performance/PerfCoreCountUtilizationChart';
import PerfDeviceKernelDurationChart from '../src/components/performance/PerfDeviceKernelDurationChart';
import PerfDeviceKernelRuntimeChart from '../src/components/performance/PerfDeviceKernelRuntimeChart';
import PerfDeviceTimeChart from '../src/components/performance/PerfDeviceTimeChart';
import PerfKernelDurationUtilizationChart from '../src/components/performance/PerfKernelDurationUtilizationChart';
import PerfOperationKernelUtilizationChart from '../src/components/performance/PerfOperationKernelUtilizationChart';
import {
    OperationBinSummary,
    PERF_CHART_MAX_BAR_COLUMNS,
    PERF_CHART_WEBGL_POINT_THRESHOLD,
    PerfChartId,
    getOperationBarHints,
} from '../src/definitions/PerformanceCharts';
import isWebGlAvailable from '../src/functions/isWebGlAvailable';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { TestProviders } from './helpers/TestProviders';
import { makeTypedPerfRow } from './helpers/perfRowFixtures';

vi.mock('../src/functions/isWebGlAvailable', () => ({ default: vi.fn(() => true) }));

vi.mock('../src/hooks/useAPI', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../src/hooks/useAPI')>()),
    usePerfMeta: () => ({ data: undefined }),
}));

const makeRows = (count: number): TypedPerfTableRow[] => {
    const row = makeTypedPerfRow();

    return Array.from({ length: count }, () => row);
};

// One operation past the budget puts two operations in each bar.
const LARGE_REPORT = [makeRows(PERF_CHART_MAX_BAR_COLUMNS + 1)];
const SMALL_REPORT = [makeRows(3)];
const BINNED_HINT_PATTERN = /^Each bar shows the/;

// One operation in the second bar that ran on 1 core for a long time: the outlier each chart's bars must keep.
const STANDOUT_ROW_INDEX = 2;
const STANDOUT_ROW = makeTypedPerfRow({ cores: 1, device_time: 9_000 });
const STANDOUT_CORES = 1;
const STANDOUT_DEVICE_TIME_NS = 9_000_000;

const withStandoutRow = (rows: TypedPerfTableRow[]): TypedPerfTableRow[] =>
    rows.map((row, index) => (index === STANDOUT_ROW_INDEX ? STANDOUT_ROW : row));

interface BarChartCase {
    name: string;
    summary: OperationBinSummary;
    standoutBarValue: number;
    renderChart: (datasets: TypedPerfTableRow[][]) => ReactElement;
}

const BAR_CHARTS: BarChartCase[] = [
    {
        name: 'Core Count + Device Kernel Runtime',
        summary: OperationBinSummary.LOWEST,
        standoutBarValue: STANDOUT_CORES,
        renderChart: (datasets) => <PerfDeviceKernelRuntimeChart datasets={datasets} />,
    },
    {
        name: 'Core Count + Utilization',
        summary: OperationBinSummary.LOWEST,
        standoutBarValue: STANDOUT_CORES,
        renderChart: (datasets) => (
            <PerfCoreCountUtilizationChart
                datasets={datasets}
                maxCores={64}
                chartId={PerfChartId.MatmulCoreCountUtilization}
            />
        ),
    },
    {
        name: 'Device Time + Ideal Time',
        summary: OperationBinSummary.HIGHEST,
        standoutBarValue: STANDOUT_DEVICE_TIME_NS,
        renderChart: (datasets) => (
            <PerfDeviceTimeChart
                datasets={datasets}
                chartId={PerfChartId.MatmulDeviceTime}
            />
        ),
    },
    {
        name: 'Device Kernel Duration + Utilization',
        summary: OperationBinSummary.HIGHEST,
        standoutBarValue: STANDOUT_DEVICE_TIME_NS,
        renderChart: (datasets) => (
            <PerfOperationKernelUtilizationChart
                datasets={datasets}
                maxCores={64}
                chartId={PerfChartId.MatmulKernelDurationUtilization}
            />
        ),
    },
];

const getLatestTraces = () => getPlotInstances().at(-1)?.data as Partial<PlotData>[];

const getBarTraces = () => getLatestTraces().filter((trace) => trace.type === 'bar');

const getLineTraces = () => getLatestTraces().filter((trace) => trace.type !== 'bar' && trace.mode !== 'markers');

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

describe('Operation bar charts on a large report', () => {
    it.each(BAR_CHARTS)(
        '$name keeps a bar and a line point per operation, with no hint, on a small report',
        ({ renderChart }) => {
            render(<TestProviders>{renderChart(SMALL_REPORT)}</TestProviders>);

            expect(getBarTraces()[0].x).toEqual([1, 2, 3]);
            getLineTraces().forEach((line) => {
                expect(line.x).toEqual([1, 2, 3]);
                expect(line.customdata).toBeUndefined();
            });
            expect(screen.queryByText(BINNED_HINT_PATTERN)).not.toBeInTheDocument();
        },
    );

    it.each(BAR_CHARTS)(
        '$name draws every trace within the column budget on a 100,000-operation report',
        ({ renderChart }) => {
            render(<TestProviders>{renderChart([makeRows(100_000)])}</TestProviders>);

            getLatestTraces().forEach((trace) =>
                expect(trace.x!.length).toBeLessThanOrEqual(PERF_CHART_MAX_BAR_COLUMNS),
            );
        },
    );

    it.each(BAR_CHARTS)(
        '$name draws at most the column budget and says each bar is a run',
        ({ renderChart, summary }) => {
            render(<TestProviders>{renderChart(LARGE_REPORT)}</TestProviders>);

            const [bars] = getBarTraces();

            expect(bars.x!.length).toBeLessThanOrEqual(PERF_CHART_MAX_BAR_COLUMNS);
            expect(bars.customdata?.[0]).toEqual([1, 2]);
            expect(screen.getByText(getOperationBarHints(2, summary)[0])).toBeInTheDocument();
        },
    );
});

describe('Operation bar charts on a large report, in detail', () => {
    it.each(BAR_CHARTS)('$name shows the last bar whole', ({ renderChart }) => {
        render(<TestProviders>{renderChart(LARGE_REPORT)}</TestProviders>);

        const [bars] = getBarTraces();
        const operationsPerBar = 2;
        const layout = getPlotInstances().at(-1)?.layout as Partial<Layout>;

        expect((bars.x as number[]).at(-1)! + operationsPerBar / 2).toBeLessThanOrEqual(
            (layout.xaxis?.range as number[])[1],
        );
    });

    it.each(BAR_CHARTS)('$name keeps the $summary value in each bar', ({ renderChart, standoutBarValue }) => {
        render(<TestProviders>{renderChart([withStandoutRow(LARGE_REPORT[0])])}</TestProviders>);

        expect(getBarTraces()[0].y?.[1]).toBe(standoutBarValue);
    });

    it.each(BAR_CHARTS)('$name bins its lines onto its bars, keeping the highest of each run', ({ renderChart }) => {
        render(<TestProviders>{renderChart(LARGE_REPORT)}</TestProviders>);

        const [bars] = getBarTraces();
        const lines = getLineTraces();

        expect(lines.length).toBeGreaterThan(0);
        lines.forEach((line) => {
            expect(line.x).toEqual(bars.x);
            expect(line.customdata?.[0]).toEqual([1, 2]);
            expect(line.hovertemplate).toContain('(highest)');
        });
    });

    it.each(BAR_CHARTS)("$name bins a short comparison report onto the long report's grid", ({ renderChart }) => {
        render(<TestProviders>{renderChart([LARGE_REPORT[0], makeRows(3)])}</TestProviders>);

        const [, comparisonBars] = getBarTraces();

        expect(comparisonBars.x).toEqual([1.5, 3.5]);
        expect(comparisonBars.customdata).toEqual([
            [1, 2],
            [3, 3],
        ]);
    });
});

describe('Operation bar charts with a short active report and a long comparison', () => {
    const SHORT_ACTIVE_OPERATIONS = 1_500;
    const LONG_COMPARISON_OPERATIONS = 100_000;
    // Sized from both reports' operations: ceil(101,500 / 2,000).
    const OPERATIONS_PER_BAR = 51;

    it.each(BAR_CHARTS)('$name sizes its bars from every report, not the first', ({ renderChart }) => {
        render(
            <TestProviders>
                {renderChart([makeRows(SHORT_ACTIVE_OPERATIONS), makeRows(LONG_COMPARISON_OPERATIONS)])}
            </TestProviders>,
        );

        const [activeBars, comparisonBars] = getBarTraces();
        const layout = getPlotInstances().at(-1)?.layout as Partial<Layout>;

        expect(activeBars.customdata?.[0]).toEqual([1, OPERATIONS_PER_BAR]);
        expect(activeBars.x).toHaveLength(Math.ceil(SHORT_ACTIVE_OPERATIONS / OPERATIONS_PER_BAR));
        expect(comparisonBars.x).toHaveLength(Math.ceil(LONG_COMPARISON_OPERATIONS / OPERATIONS_PER_BAR));
        expect(activeBars.x!.length + comparisonBars.x!.length).toBeLessThanOrEqual(PERF_CHART_MAX_BAR_COLUMNS);
        expect((layout.xaxis?.range as number[])[1]).toBeGreaterThanOrEqual(
            (comparisonBars.x as number[]).at(-1)! + OPERATIONS_PER_BAR / 2,
        );
    });
});

describe('Marker scatter charts on a large report', () => {
    it.each<{ name: string; renderChart: (datasets: TypedPerfTableRow[][]) => ReactElement }>([
        {
            name: 'Device Kernel Duration vs Core Count',
            renderChart: (datasets) => <PerfDeviceKernelDurationChart datasets={datasets} />,
        },
        {
            name: 'Utilization vs Device Kernel Duration',
            renderChart: (datasets) => (
                <PerfKernelDurationUtilizationChart
                    datasets={datasets}
                    maxCores={64}
                    chartId={PerfChartId.MatmulUtilizationVsKernelDuration}
                />
            ),
        },
    ])('$name draws through WebGL only past the threshold', ({ renderChart }) => {
        render(<TestProviders>{renderChart([makeRows(PERF_CHART_WEBGL_POINT_THRESHOLD)])}</TestProviders>);
        expect(getLatestTraces()[0].type).toBe('scatter');

        cleanup();
        render(<TestProviders>{renderChart([makeRows(PERF_CHART_WEBGL_POINT_THRESHOLD + 1)])}</TestProviders>);
        expect(getLatestTraces()[0].type).toBe('scattergl');

        // Without WebGL, Plotly would cover a scattergl plot with an error panel instead of its points.
        cleanup();
        vi.mocked(isWebGlAvailable).mockReturnValueOnce(false);
        render(<TestProviders>{renderChart([makeRows(PERF_CHART_WEBGL_POINT_THRESHOLD + 1)])}</TestProviders>);
        expect(getLatestTraces()[0].type).toBe('scatter');
    });
});
