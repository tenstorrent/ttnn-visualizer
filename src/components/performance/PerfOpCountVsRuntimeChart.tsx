// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useMemo } from 'react';
import { PlotData } from 'plotly.js';
import { useAtomValue } from 'jotai';
import { Marker } from '../../definitions/PerfTable';
import { TypedPerfTableRow } from '../../model/PerfTable';
import { PlotConfiguration } from '../../definitions/PlotConfigurations';
import {
    OnOpCodeClick,
    OpCountVsRuntimeColumn,
    PERF_CHART_LABELS,
    PerfChartId,
} from '../../definitions/PerformanceCharts';
import { useHandlePerfChartPlotClick } from '../../hooks/useHandlePerfChartPlotClick';
import { escapePlotlyTemplateText } from '../../functions/formatting';
import getPlotLabel from '../../functions/getPlotLabel';
import { groupPerfRowsByOpCode } from '../../functions/groupPerfRowsByOpCode';
import PerfChart from './PerfChart';
import PerfChartOpCodePicker from './PerfChartOpCodePicker';
import { activePerformanceReportAtom, comparisonPerformanceReportListAtom } from '../../store/app';

interface PerfOpCountVsRuntimeChartProps {
    selectedOpCodes: Marker[];
    datasets?: TypedPerfTableRow[][];
    onOpCodeClick?: OnOpCodeClick;
}

const NO_DATASETS: TypedPerfTableRow[][] = [];

function PerfOpCountVsRuntimeChart({
    selectedOpCodes,
    datasets = NO_DATASETS,
    onOpCodeClick,
}: PerfOpCountVsRuntimeChartProps) {
    const perfReport = useAtomValue(activePerformanceReportAtom);
    const comparisonReportList = useAtomValue(comparisonPerformanceReportListAtom);
    const groupedDatasets = useMemo(() => datasets.map((data) => groupPerfRowsByOpCode(data)), [datasets]);

    // Dataset order, then first appearance within each: the order the bars stack in.
    const opCodes = useMemo(
        () => [...new Set(groupedDatasets.flatMap((grouped) => [...grouped.byOpCode.keys()]))],
        [groupedDatasets],
    );

    const selectedOpCodeSet = useMemo(
        () => new Set(selectedOpCodes.map((selected) => selected.opCode)),
        [selectedOpCodes],
    );

    const colourByOpCode = useMemo(
        () => new Map<string, Marker['colour']>(selectedOpCodes.map((marker) => [marker.opCode, marker.colour])),
        [selectedOpCodes],
    );

    const filteredOpCodes = useMemo(
        () => opCodes.filter((opCode) => selectedOpCodeSet.has(opCode)),
        [opCodes, selectedOpCodeSet],
    );

    const handlePlotClick = useHandlePerfChartPlotClick(onOpCodeClick);

    const opCountData = useMemo(
        () =>
            datasets.map((data, dataIndex) =>
                filteredOpCodes.map(
                    (opCode) =>
                        ({
                            x: [`${OpCountVsRuntimeColumn.OpCount} ${datasets.length > 1 ? `(${dataIndex + 1})` : ''}`],
                            y: [(groupedDatasets[dataIndex].byOpCode.get(opCode)?.count ?? 0) / data.length],
                            type: 'bar',
                            name: getPlotLabel(dataIndex, perfReport?.reportName, comparisonReportList),
                            hovertemplate: `${escapePlotlyTemplateText(opCode)}<br />%{y:.1%}`,
                            customdata: [opCode],
                            marker: {
                                color: colourByOpCode.get(opCode),
                            },
                        }) as Partial<PlotData>,
                ),
            ),
        [datasets, groupedDatasets, filteredOpCodes, colourByOpCode, perfReport, comparisonReportList],
    );

    const opDeviceTimeData = useMemo(
        () =>
            groupedDatasets.map((grouped, dataIndex) =>
                filteredOpCodes.map(
                    (opCode) =>
                        ({
                            x: [
                                `${OpCountVsRuntimeColumn.DeviceTime} ${groupedDatasets.length > 1 ? `(${dataIndex + 1})` : ''}`,
                            ],
                            y: [
                                grouped.totalDeviceTime > 0
                                    ? (grouped.byOpCode.get(opCode)?.deviceTime ?? 0) / grouped.totalDeviceTime
                                    : 0,
                            ],
                            type: 'bar',
                            name: getPlotLabel(dataIndex, perfReport?.reportName, comparisonReportList),
                            hovertemplate: `${escapePlotlyTemplateText(opCode)}<br />%{y:.1%}`,
                            customdata: [opCode],
                            marker: {
                                color: colourByOpCode.get(opCode),
                            },
                        }) as Partial<PlotData>,
                ),
            ),
        [groupedDatasets, filteredOpCodes, colourByOpCode, perfReport, comparisonReportList],
    );

    const chartData = useMemo(
        () => [...opCountData.flat(), ...opDeviceTimeData.flat()],
        [opCountData, opDeviceTimeData],
    );

    // Memoized because PerfChart derives the Plotly layout from it, and a fresh object redraws
    // the chart — and re-reads the chart chrome from the stylesheet — on every render.
    const configuration = useMemo<PlotConfiguration>(
        () => ({
            // No margin override: all-zero was previously ignored by PerfChart and would now
            // clip category labels (xaxis has no automargin).
            barMode: 'stack',
            yAxis: {
                tickformat: '.0%',
                range: [0, 1],
            },
        }),
        [],
    );

    // Without an op code to offer the picker draws nothing, and an empty controls row would still take space.
    const controls = useMemo(
        () =>
            onOpCodeClick && filteredOpCodes.length > 0 ? (
                <PerfChartOpCodePicker
                    opCodes={filteredOpCodes}
                    onOpCodeClick={onOpCodeClick}
                    chartName={PERF_CHART_LABELS[PerfChartId.OpCountVsRuntime]}
                />
            ) : undefined,
        [filteredOpCodes, onOpCodeClick],
    );

    return (
        <PerfChart
            chartId={PerfChartId.OpCountVsRuntime}
            chartData={chartData}
            configuration={configuration}
            onPlotClick={onOpCodeClick ? handlePlotClick : undefined}
            controls={controls}
        />
    );
}

export default PerfOpCountVsRuntimeChart;
