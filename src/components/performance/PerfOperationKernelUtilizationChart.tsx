// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useMemo } from 'react';
import { useAtomValue } from 'jotai';
import { TypedPerfTableRow } from '../../model/PerfTable';
import PerfChart from './PerfChart';
import {
    PlotConfiguration,
    getDeviceUtilizationAxisConfig,
    getNsAxisConfig,
} from '../../definitions/PlotConfigurations';
import {
    OperationBinSummary,
    PERF_CHART_LABELS,
    PERF_CHART_SOURCES,
    PerfChartId,
    getOperationBarHints,
} from '../../definitions/PerformanceCharts';
import { getAxisUpperRange } from '../../functions/perfFunctions';
import getDeviceTimeNs from '../../functions/getDeviceTimeNs';
import { buildOperationBarTraces, buildUtilisationTraces } from '../../functions/perfChartTraces';
import { activePerformanceReportAtom, comparisonPerformanceReportListAtom, mergeDevicesAtom } from '../../store/app';
import PerfMultiDeviceNotice from './PerfMultiDeviceNotice';
import { getMaxFiniteValue } from '../../functions/numericExtent';

interface PerfOperationKernelUtilizationChartProps {
    datasets?: TypedPerfTableRow[][];
    maxCores: number;
    chartId: PerfChartId;
}

function PerfOperationKernelUtilizationChart({
    datasets = [],
    maxCores,
    chartId,
}: PerfOperationKernelUtilizationChartProps) {
    const reportName = useAtomValue(activePerformanceReportAtom)?.reportName ?? null;
    const comparisonReportList = useAtomValue(comparisonPerformanceReportListAtom);
    const mergeDevices = useAtomValue(mergeDevicesAtom);

    const {
        traces: chartDataDuration,
        operationsPerBar,
        barsEnd,
    } = useMemo(
        () =>
            buildOperationBarTraces(datasets, getDeviceTimeNs, {
                valueHoverTemplate: 'Duration: %{y} ns',
                summary: OperationBinSummary.HIGHEST,
                reportName,
                comparisonReportList,
            }),
        [datasets, reportName, comparisonReportList],
    );

    const { traces: chartDataUtilization, maxValue: maxY2Value } = useMemo(
        () => buildUtilisationTraces(datasets, maxCores, { reportName, comparisonReportList }),
        [datasets, maxCores, reportName, comparisonReportList],
    );

    const maxYValue = useMemo(
        () => Math.max(0, getMaxFiniteValue(datasets.flatMap((data) => data.map(getDeviceTimeNs)))),
        [datasets],
    );

    // Memoized because PerfChart derives the Plotly layout from it, and a fresh object redraws
    // the chart — and re-reads the chart chrome from the stylesheet — on every render.
    const configuration = useMemo<PlotConfiguration>(
        () => ({
            margin: {
                l: 100,
                r: 50,
                b: 50,
                t: 10,
            },
            showLegend: true,
            xAxis: {
                range: [0, Math.max(getAxisUpperRange(datasets), barsEnd)],
                title: {
                    text: 'Operation',
                },
            },
            yAxis: getNsAxisConfig('Device Kernel Duration (ns)', {
                range: [0, maxYValue],
            }),
            yAxis2: getDeviceUtilizationAxisConfig(maxY2Value),
        }),
        [datasets, barsEnd, maxYValue, maxY2Value],
    );

    const chartData = useMemo(
        () => [...chartDataDuration, ...chartDataUtilization],
        [chartDataDuration, chartDataUtilization],
    );

    return (
        <>
            {maxY2Value > 0 && mergeDevices && <PerfMultiDeviceNotice />}
            <PerfChart
                id={chartId}
                title={PERF_CHART_LABELS[chartId]}
                source={PERF_CHART_SOURCES[chartId]}
                chartData={chartData}
                configuration={configuration}
                hints={getOperationBarHints(operationsPerBar, OperationBinSummary.HIGHEST)}
            />
        </>
    );
}

export default PerfOperationKernelUtilizationChart;
