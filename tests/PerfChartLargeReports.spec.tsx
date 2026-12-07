// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import type { PlotData } from 'plotly.js';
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

const BAR_CHARTS: { name: string; renderChart: (datasets: TypedPerfTableRow[][]) => ReactElement }[] = [
    {
        name: 'Core Count + Device Kernel Runtime',
        renderChart: (datasets) => <PerfDeviceKernelRuntimeChart datasets={datasets} />,
    },
    {
        name: 'Core Count + Utilization',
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
        renderChart: (datasets) => (
            <PerfDeviceTimeChart
                datasets={datasets}
                chartId={PerfChartId.MatmulDeviceTime}
            />
        ),
    },
    {
        name: 'Device Kernel Duration + Utilization',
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
