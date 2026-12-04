// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { PlotData } from 'plotly.js';
import { useMemo } from 'react';
import { useAtomValue } from 'jotai';
import { TypedPerfTableRow } from '../../model/PerfTable';
import PerfChart from './PerfChart';
import {
    PlotConfiguration,
    getDeviceUtilizationAxisConfig,
    getNsAxisConfig,
} from '../../definitions/PlotConfigurations';
import { PERF_CHART_LABELS, PerfChartId } from '../../definitions/PerformanceCharts';
import { getAxisUpperRange } from '../../functions/perfFunctions';
import getDeviceTimeNs from '../../functions/getDeviceTimeNs';
import {
    buildUtilisationTraces,
    getOperationHoverTemplate,
    getReportTraceFields,
} from '../../functions/perfChartTraces';
import { activePerformanceReportAtom, comparisonPerformanceReportListAtom, mergeDevicesAtom } from '../../store/app';
import { getPrimaryDataColours } from '../../definitions/PerformancePlotColours';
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

    const chartDataDuration = useMemo(
        () =>
            datasets.map((data, dataIndex) => ({
                ...getReportTraceFields(data, dataIndex, { reportName, comparisonReportList }),
                y: data.map(getDeviceTimeNs),
                type: 'bar',
                hovertemplate: getOperationHoverTemplate('Duration: %{y} ns'),
                marker: {
                    color: getPrimaryDataColours(dataIndex),
                },
            })) as Partial<PlotData>[],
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
                range: [0, getAxisUpperRange(datasets)],
                title: {
                    text: 'Operation',
                },
            },
            yAxis: getNsAxisConfig('Device Kernel Duration (ns)', {
                range: [0, maxYValue],
            }),
            yAxis2: getDeviceUtilizationAxisConfig(maxY2Value),
        }),
        [datasets, maxYValue, maxY2Value],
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
                chartData={chartData}
                configuration={configuration}
            />
        </>
    );
}

export default PerfOperationKernelUtilizationChart;
