// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { PlotData } from 'plotly.js';
import { useMemo } from 'react';
import { useAtomValue } from 'jotai';
import { TypedPerfTableRow } from '../../model/PerfTable';
import PerfChart from './PerfChart';
import {
    PERF_CHART_WIDE_LEFT_MARGIN,
    PlotConfiguration,
    getCoreCountAxisConfig,
    getNsAxisConfig,
} from '../../definitions/PlotConfigurations';
import {
    OperationBinSummary,
    PERF_CHART_LABELS,
    PerfChartId,
    getOperationBarHints,
} from '../../definitions/PerformanceCharts';
import getPlotLabel from '../../functions/getPlotLabel';
import getDeviceTimeNs from '../../functions/getDeviceTimeNs';
import { activePerformanceReportAtom, comparisonPerformanceReportListAtom } from '../../store/app';
import { getSecondaryDataColours } from '../../definitions/PerformancePlotColours';
import { buildOperationBarTraces, getRowCores } from '../../functions/perfChartTraces';
import { usePerfMeta } from '../../hooks/useAPI';
import { resolveMaxCores } from '../../functions/getCoreCount';

interface PerfDeviceKernelRuntimeChartProps {
    datasets?: TypedPerfTableRow[][];
}

function PerfDeviceKernelRuntimeChart({ datasets = [] }: PerfDeviceKernelRuntimeChartProps) {
    const { data: deviceMeta } = usePerfMeta();
    const perfReport = useAtomValue(activePerformanceReportAtom);
    const comparisonReportList = useAtomValue(comparisonPerformanceReportListAtom);
    const maxDataSize = datasets.reduce((max, data) => Math.max(max, data?.length || 0), 0);
    const maxCores = resolveMaxCores(deviceMeta, datasets[0] ?? []);

    const {
        traces: chartDataCoreCount,
        operationsPerBar,
        barsEnd,
    } = useMemo(
        () =>
            buildOperationBarTraces(datasets, getRowCores, {
                valueHoverTemplate: 'Cores: %{y}',
                summary: OperationBinSummary.LOWEST,
                reportName: perfReport?.reportName ?? null,
                comparisonReportList,
            }),
        [datasets, perfReport, comparisonReportList],
    );

    const chartDataDuration = useMemo(
        () =>
            datasets.map((data, dataIndex) => ({
                x: data?.map((_row, index) => index + 1),
                y: data?.map(getDeviceTimeNs),
                yaxis: 'y2',
                hovertemplate: `Operation: %{x}<br />Device Kernel Duration: %{y} ns`,
                name: getPlotLabel(dataIndex, perfReport?.reportName, comparisonReportList),
                showlegend: true,
                legendgroup: `group${dataIndex}`,
                marker: {
                    color: getSecondaryDataColours(dataIndex),
                },
            })) as Partial<PlotData>[],
        [datasets, perfReport, comparisonReportList],
    );

    // Memoized because PerfChart derives the Plotly layout from it, and a fresh object redraws
    // the chart — and re-reads the chart chrome from the stylesheet — on every render.
    const configuration = useMemo<PlotConfiguration>(
        () => ({
            margin: PERF_CHART_WIDE_LEFT_MARGIN,
            showLegend: true,
            xAxis: {
                title: { text: 'Operation' },
                range: [0, Math.max(maxDataSize, barsEnd)],
            },
            yAxis: getCoreCountAxisConfig(maxCores),
            yAxis2: getNsAxisConfig('Device Kernel Duration (ns)'),
        }),
        [maxDataSize, barsEnd, maxCores],
    );

    const chartData = useMemo(
        () => [...chartDataCoreCount, ...chartDataDuration],
        [chartDataCoreCount, chartDataDuration],
    );

    return (
        <PerfChart
            id={PerfChartId.CoreCountKernelRuntime}
            title={PERF_CHART_LABELS[PerfChartId.CoreCountKernelRuntime]}
            chartData={chartData}
            configuration={configuration}
            hints={getOperationBarHints(operationsPerBar, OperationBinSummary.LOWEST)}
        />
    );
}

export default PerfDeviceKernelRuntimeChart;
