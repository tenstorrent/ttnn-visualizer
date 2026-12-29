// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import type { PlotData } from 'plotly.js';
import { useMemo } from 'react';
import { Marker } from '../../definitions/PerfTable';
import { TypedPerfTableRow } from '../../model/PerfTable';
import { OnOpCodeClick, PERF_CHART_LABELS, PerfChartId } from '../../definitions/PerformanceCharts';
import { PerfPieChartLayout } from '../../definitions/PlotConfigurations';
import { useHandlePerfChartPlotClick } from '../../hooks/useHandlePerfChartPlotClick';
import { groupPerfRowsByOpCode } from '../../functions/groupPerfRowsByOpCode';
import PerfChart from './PerfChart';
import PerfChartOpCodePicker from './PerfChartOpCodePicker';

interface PerfOperationTypesChartProps {
    reportTitle: string;
    opCodes: Marker[];
    data?: TypedPerfTableRow[];
    className?: string;
    id?: string;
    onOpCodeClick?: OnOpCodeClick;
}

const NO_ROWS: TypedPerfTableRow[] = [];

function PerfOperationTypesChart({
    reportTitle,
    data = NO_ROWS,
    opCodes,
    className = '',
    id,
    onOpCodeClick,
}: PerfOperationTypesChartProps) {
    const groupedRows = useMemo(() => groupPerfRowsByOpCode(data), [data]);
    // Shared by the slices and the picker, so the keyboard path offers exactly what a click can.
    const opCodeList = useMemo(() => [...groupedRows.byOpCode.keys()], [groupedRows]);
    const handlePlotClick = useHandlePerfChartPlotClick(onOpCodeClick);

    const colourByOpCode = useMemo(
        () => new Map<string, Marker['colour']>(opCodes.map((marker) => [marker.opCode, marker.colour])),
        [opCodes],
    );

    // A single-trace list, memoised whole: PerfChart re-plots whenever the list it is handed is new.
    // The trace gets its own copies of the op code list: Plotly may write into the arrays it is
    // handed, and the picker below reads the same list.
    const chartData = useMemo(
        () => [
            {
                values: [...groupedRows.byOpCode.values()].map((group) => group.count),
                labels: [...opCodeList],
                customdata: [...opCodeList],
                type: 'pie',
                textinfo: 'percent',
                hovertemplate: `%{label}<br />Count: %{value}<extra></extra>`,
                marker: {
                    colors: opCodeList.map((opCode) => colourByOpCode.get(opCode)),
                },
                outsidetextfont: {
                    color: 'white',
                },
            } as Partial<PlotData>,
        ],
        [groupedRows, opCodeList, colourByOpCode],
    );

    // Each report has its own pie, so the picker names the report as well as the chart.
    const controls = useMemo(
        () =>
            onOpCodeClick && opCodeList.length > 0 ? (
                <PerfChartOpCodePicker
                    opCodes={opCodeList}
                    onOpCodeClick={onOpCodeClick}
                    chartName={
                        reportTitle
                            ? `${PERF_CHART_LABELS[PerfChartId.OperationTypes]} (${reportTitle})`
                            : PERF_CHART_LABELS[PerfChartId.OperationTypes]
                    }
                />
            ) : undefined,
        [opCodeList, onOpCodeClick, reportTitle],
    );

    return (
        <PerfChart
            chartId={PerfChartId.OperationTypes}
            id={id}
            subtitle={<p>{reportTitle}</p>}
            className={className}
            chartData={chartData}
            layout={PerfPieChartLayout}
            onPlotClick={onOpCodeClick ? handlePlotClick : undefined}
            controls={controls}
        />
    );
}

export default PerfOperationTypesChart;
