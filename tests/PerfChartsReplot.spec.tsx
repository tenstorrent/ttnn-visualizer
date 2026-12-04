// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { ReactElement } from 'react';
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import PerfCharts from '../src/components/performance/PerfCharts';
import PerfCoreCountUtilizationChart from '../src/components/performance/PerfCoreCountUtilizationChart';
import PerfDeviceKernelDurationChart from '../src/components/performance/PerfDeviceKernelDurationChart';
import PerfDeviceKernelRuntimeChart from '../src/components/performance/PerfDeviceKernelRuntimeChart';
import PerfDeviceTimeChart from '../src/components/performance/PerfDeviceTimeChart';
import PerfDurationHistogram from '../src/components/performance/PerfDurationHistogram';
import PerfKernelDurationUtilizationChart from '../src/components/performance/PerfKernelDurationUtilizationChart';
import PerfOpCountVsRuntimeChart from '../src/components/performance/PerfOpCountVsRuntimeChart';
import PerfOperationKernelUtilizationChart from '../src/components/performance/PerfOperationKernelUtilizationChart';
import PerfOperationTypesChart from '../src/components/performance/PerfOperationTypesChart';
import { MarkerColours } from '../src/definitions/PerfTable';
import { PerfChartId } from '../src/definitions/PerformanceCharts';
import { TestProviders } from './helpers/TestProviders';
import { makeTypedPerfRow } from './helpers/perfRowFixtures';

// react-plotly.js calls Plotly.react whenever data, layout or config changes by reference, so a
// chart that hands it a fresh object on every render re-plots on every render of the tab (#2331).
// Every fixture is module-level, so both renders pass the very same props. Each render builds a
// fresh element from them: React skips re-rendering an element it has already been handed.

const ROWS = [
    makeTypedPerfRow({ id: 1, raw_op_code: 'Matmul', device_time: 1_000, cores: 16 }),
    makeTypedPerfRow({ id: 2, raw_op_code: 'Conv2d', op_code: 'Conv2d', device_time: 3_000, cores: 32 }),
];
const COMPARISON_ROWS = [makeTypedPerfRow({ id: 1, raw_op_code: 'Matmul', device_time: 2_000, cores: 8 })];
const DATASETS = [ROWS, COMPARISON_ROWS];
const COMPARISON_DATASETS = [COMPARISON_ROWS];
const MARKERS = [
    { opCode: 'Matmul', colour: MarkerColours[0] },
    { opCode: 'Conv2d', colour: MarkerColours[1] },
];
const MAX_CORES = 64;

const renderTwice = (renderChart: () => ReactElement) => {
    const { rerender } = render(<TestProviders>{renderChart()}</TestProviders>);
    const firstRenderCount = getPlotInstances().length;

    rerender(<TestProviders>{renderChart()}</TestProviders>);

    const instances = getPlotInstances();
    return { first: instances.slice(0, firstRenderCount), second: instances.slice(firstRenderCount) };
};

const expectNoReplot = (renderChart: () => ReactElement) => {
    const { first, second } = renderTwice(renderChart);

    expect(first.length).toBeGreaterThan(0);
    expect(second).toHaveLength(first.length);

    second.forEach((instance, index) => {
        expect(instance.data).toBe(first[index].data);
        expect(instance.layout).toBe(first[index].layout);
        expect(instance.config).toBe(first[index].config);
    });
};

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

describe('Performance charts hand Plotly the same figure across a re-render with unchanged props', () => {
    it.each<[string, () => ReactElement]>([
        [
            'PerfDurationHistogram',
            () => (
                <PerfDurationHistogram
                    rows={ROWS}
                    selectedOpCodes={MARKERS}
                />
            ),
        ],
        [
            'PerfOpCountVsRuntimeChart',
            () => (
                <PerfOpCountVsRuntimeChart
                    datasets={DATASETS}
                    selectedOpCodes={MARKERS}
                />
            ),
        ],
        ['PerfDeviceKernelRuntimeChart', () => <PerfDeviceKernelRuntimeChart datasets={DATASETS} />],
        ['PerfDeviceKernelDurationChart', () => <PerfDeviceKernelDurationChart datasets={DATASETS} />],
        [
            'PerfOperationTypesChart',
            () => (
                <PerfOperationTypesChart
                    reportTitle='active-report'
                    data={ROWS}
                    opCodes={MARKERS}
                />
            ),
        ],
        [
            // A comparison listed before its rows load passes no data: the default must be stable too.
            'PerfOperationTypesChart without data',
            () => (
                <PerfOperationTypesChart
                    reportTitle='comparison-report'
                    opCodes={MARKERS}
                />
            ),
        ],
        [
            'PerfCoreCountUtilizationChart',
            () => (
                <PerfCoreCountUtilizationChart
                    datasets={DATASETS}
                    maxCores={MAX_CORES}
                    chartId={PerfChartId.MatmulCoreCountUtilization}
                />
            ),
        ],
        [
            'PerfDeviceTimeChart',
            () => (
                <PerfDeviceTimeChart
                    datasets={DATASETS}
                    chartId={PerfChartId.MatmulDeviceTime}
                />
            ),
        ],
        [
            'PerfOperationKernelUtilizationChart',
            () => (
                <PerfOperationKernelUtilizationChart
                    datasets={DATASETS}
                    maxCores={MAX_CORES}
                    chartId={PerfChartId.MatmulKernelDurationUtilization}
                />
            ),
        ],
        [
            'PerfKernelDurationUtilizationChart',
            () => (
                <PerfKernelDurationUtilizationChart
                    datasets={DATASETS}
                    maxCores={MAX_CORES}
                    chartId={PerfChartId.MatmulUtilizationVsKernelDuration}
                />
            ),
        ],
    ])('%s', (_name, renderChart) => {
        expectNoReplot(renderChart);
    });

    // Pins the datasets PerfCharts derives for the charts it renders, not only the charts themselves.
    it('PerfCharts', () => {
        expectNoReplot(() => (
            <PerfCharts
                filteredPerfData={ROWS}
                comparisonData={COMPARISON_DATASETS}
                selectedOpCodes={MARKERS}
            />
        ));
    });
});
