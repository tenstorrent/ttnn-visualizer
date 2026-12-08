// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { PlotData } from 'plotly.js';
import { useMemo } from 'react';
import { useAtomValue } from 'jotai';
import { TypedPerfTableRow } from '../../model/PerfTable';
import PerfChart from './PerfChart';
import { PlotConfiguration, getNsAxisConfig } from '../../definitions/PlotConfigurations';
import { PERF_CHART_LABELS, PERF_CHART_SOURCES, PerfChartId } from '../../definitions/PerformanceCharts';
import getPlotLabel from '../../functions/getPlotLabel';
import getDeviceTimeNs from '../../functions/getDeviceTimeNs';
import { activePerformanceReportAtom, comparisonPerformanceReportListAtom } from '../../store/app';
import { getPrimaryDataColours } from '../../definitions/PerformancePlotColours';
import { getMarkerScatterType } from '../../functions/perfChartTraces';

interface PerfDeviceKernelDurationChartProps {
    datasets?: TypedPerfTableRow[][];
}

function PerfDeviceKernelDurationChart({ datasets = [] }: PerfDeviceKernelDurationChartProps) {
    const perfReport = useAtomValue(activePerformanceReportAtom);
    const comparisonReportList = useAtomValue(comparisonPerformanceReportListAtom);

    const chartData = useMemo(() => {
        const type = getMarkerScatterType(datasets);

        return datasets.map((data, dataIndex) => ({
            x: data?.map((row) => row.cores),
            y: data?.map(getDeviceTimeNs),
            mode: 'markers',
            type,
            name: getPlotLabel(dataIndex, perfReport?.reportName, comparisonReportList),
            marker: {
                size: 10,
                color: getPrimaryDataColours(dataIndex),
            },
            hovertemplate: `Cores: %{x}<br />Device Kernel Duration: %{y} ns`,
        })) as Partial<PlotData>[];
    }, [datasets, comparisonReportList, perfReport]);

    // Memoized because PerfChart derives the Plotly layout from it, and a fresh object redraws
    // the chart — and re-reads the chart chrome from the stylesheet — on every render.
    const configuration = useMemo<PlotConfiguration>(
        () => ({
            showLegend: true,
            xAxis: {
                title: {
                    text: 'Core Count',
                },
            },
            yAxis: getNsAxisConfig('Device Kernel Duration (ns)'),
        }),
        [],
    );

    return (
        <PerfChart
            id={PerfChartId.KernelDurationVsCoreCount}
            title={PERF_CHART_LABELS[PerfChartId.KernelDurationVsCoreCount]}
            source={PERF_CHART_SOURCES[PerfChartId.KernelDurationVsCoreCount]}
            chartData={chartData}
            configuration={configuration}
        />
    );
}

export default PerfDeviceKernelDurationChart;
