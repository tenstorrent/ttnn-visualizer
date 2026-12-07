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
    PERF_CHART_MAX_BAR_COLUMNS,
    PERF_CHART_WEBGL_POINT_THRESHOLD,
    PerfChartId,
    getOperationBarHints,
} from '../src/definitions/PerformanceCharts';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { TestProviders } from './helpers/TestProviders';
import { makeTypedPerfRow } from './helpers/perfRowFixtures';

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
const [BINNED_HINT] = getOperationBarHints(2);

// One tall operation in the second bar, raising both its core count and its device time.
const TALL_ROW_INDEX = 2;
const TALL_ROW = makeTypedPerfRow({ cores: 63, device_time: 9_000 });
const TALL_CORES = 63;
const TALL_DEVICE_TIME_NS = 9_000_000;

const withTallRow = (rows: TypedPerfTableRow[]): TypedPerfTableRow[] =>
    rows.map((row, index) => (index === TALL_ROW_INDEX ? TALL_ROW : row));

interface BarChartCase {
    name: string;
    tallBarValue: number;
    renderChart: (datasets: TypedPerfTableRow[][]) => ReactElement;
}

const BAR_CHARTS: BarChartCase[] = [
    {
        name: 'Core Count + Device Kernel Runtime',
        tallBarValue: TALL_CORES,
        renderChart: (datasets) => <PerfDeviceKernelRuntimeChart datasets={datasets} />,
    },
    {
        name: 'Core Count + Utilization',
        tallBarValue: TALL_CORES,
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
        tallBarValue: TALL_DEVICE_TIME_NS,
        renderChart: (datasets) => (
            <PerfDeviceTimeChart
                datasets={datasets}
                chartId={PerfChartId.MatmulDeviceTime}
            />
        ),
    },
    {
        name: 'Device Kernel Duration + Utilization',
        tallBarValue: TALL_DEVICE_TIME_NS,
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

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

describe('Operation bar charts on a large report', () => {
    it.each(BAR_CHARTS)('$name keeps a bar per operation, with no hint, on a small report', ({ renderChart }) => {
        render(<TestProviders>{renderChart(SMALL_REPORT)}</TestProviders>);

        expect(getBarTraces()[0].x).toEqual([1, 2, 3]);
        expect(screen.queryByText(BINNED_HINT)).not.toBeInTheDocument();
    });

    it.each(BAR_CHARTS)('$name draws at most the column budget and says each bar is a run', ({ renderChart }) => {
        render(<TestProviders>{renderChart(LARGE_REPORT)}</TestProviders>);

        const [bars] = getBarTraces();

        expect(bars.x!.length).toBeLessThanOrEqual(PERF_CHART_MAX_BAR_COLUMNS);
        expect(bars.customdata?.[0]).toEqual([1, 2]);
        expect(screen.getByText(BINNED_HINT)).toBeInTheDocument();
    });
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

    it.each(BAR_CHARTS)('$name keeps the highest value in each bar', ({ renderChart, tallBarValue }) => {
        render(<TestProviders>{renderChart([withTallRow(LARGE_REPORT[0])])}</TestProviders>);

        expect(getBarTraces()[0].y?.[1]).toBe(tallBarValue);
    });

    it.each(BAR_CHARTS)('$name keeps its lines at one point per operation', ({ renderChart }) => {
        render(<TestProviders>{renderChart(LARGE_REPORT)}</TestProviders>);

        const lines = getLatestTraces().filter((trace) => trace.type !== 'bar' && trace.mode !== 'markers');

        expect(lines.length).toBeGreaterThan(0);
        lines.forEach((line) => {
            expect(line.x).toHaveLength(LARGE_REPORT[0].length);
            expect(line.x?.[0]).toBe(1);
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
    });
});
