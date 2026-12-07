// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import type { PlotData } from 'plotly.js';
import { TypedPerfTableRow } from '../model/PerfTable';
import { getPrimaryDataColours, getSecondaryDataColours } from '../definitions/PerformancePlotColours';
import { PERF_CHART_MAX_BAR_COLUMNS, PERF_CHART_WEBGL_POINT_THRESHOLD } from '../definitions/PerformanceCharts';
import { binOperationSeries, getBinnedBarsEnd, getOperationBucketSize } from './binOperationSeries';
import getCoreUtilization from './getCoreUtilization';
import getPlotLabel from './getPlotLabel';
import isValidNumber from './isValidNumber';
import { getMaxFiniteValue, getMaxValue } from './numericExtent';

export interface ReportLabels {
    reportName: string | null;
    comparisonReportList: string[] | null;
}

interface SecondaryLineTraceOptions extends ReportLabels {
    valueHoverTemplate: string;
    yaxis?: PlotData['yaxis'];
}

interface OperationBarTraceOptions extends ReportLabels {
    valueHoverTemplate: string;
}

export interface OperationBarTraces {
    traces: Partial<PlotData>[];
    /** 1 when every operation has its own bar. */
    operationsPerBar: number;
    /** The x the axis must reach to show the last binned bar whole; see `getBinnedBarsEnd`. */
    barsEnd: number;
}

interface SecondaryLineTraces {
    traces: Partial<PlotData>[];
    maxValue: number;
}

const hasValueAt = (values: (number | null)[], index: number) => isValidNumber(values[index]);

export const getOperationHoverTemplate = (valueHoverTemplate: string): string =>
    `<b>%{data.name}</b><br />Operation: %{x}<br />${valueHoverTemplate}<extra></extra>`;

export const getBinnedOperationHoverTemplate = (valueHoverTemplate: string): string =>
    `<b>%{data.name}</b><br />Operations: %{customdata[0]}–%{customdata[1]}<br />${valueHoverTemplate} (highest)<extra></extra>`;

const getMaxDatasetLength = (datasets: unknown[][]): number =>
    datasets.reduce((max, data) => Math.max(max, data.length), 0);

export const getRowCores = (row: TypedPerfTableRow): number | null => row.cores;

/** Above the threshold an SVG scatter costs a DOM node per point, so it draws through WebGL instead. */
export const getMarkerScatterType = (datasets: unknown[][]): 'scatter' | 'scattergl' =>
    datasets.reduce((count, data) => count + data.length, 0) > PERF_CHART_WEBGL_POINT_THRESHOLD
        ? 'scattergl'
        : 'scatter';

// What every trace of a report shares, so a chart's bars and line for that report stay paired.
export const getReportLabelFields = (
    dataIndex: number,
    { reportName, comparisonReportList }: ReportLabels,
): { name: string | undefined; legendgroup: string } => ({
    name: getPlotLabel(dataIndex, reportName, comparisonReportList),
    legendgroup: `group${dataIndex}`,
});

// The report's shared fields, plotted at one x per operation.
export const getReportTraceFields = (
    data: TypedPerfTableRow[],
    dataIndex: number,
    reportLabels: ReportLabels,
): { x: number[]; name: string | undefined; legendgroup: string } => ({
    x: data.map((_row, index) => index + 1),
    ...getReportLabelFields(dataIndex, reportLabels),
});

// Plotly's lines mode draws nothing for a value with no neighbour on either side, so those values get a
// markers-only trace; it skips hover, since the line trace already hovers on them. Sparse data can isolate
// thousands of values, and an SVG marker is a DOM node each, so past the threshold they draw through WebGL.
export const buildLineTracesWithIsolatedMarkers = (
    line: Partial<PlotData> & { x: number[]; y: (number | null)[] },
): Partial<PlotData>[] => {
    const { x, y } = line;
    const isolated = y.flatMap((_value, index) =>
        hasValueAt(y, index) && !hasValueAt(y, index - 1) && !hasValueAt(y, index + 1) ? [index] : [],
    );

    if (isolated.length === 0) {
        return [line];
    }

    return [
        line,
        {
            x: isolated.map((index) => x[index]),
            y: isolated.map((index) => y[index]),
            ...(getMarkerScatterType([isolated]) === 'scattergl' ? { type: 'scattergl' as const } : {}),
            mode: 'markers',
            yaxis: line.yaxis,
            legendgroup: line.legendgroup,
            showlegend: false,
            hoverinfo: 'skip',
            marker: { ...line.marker },
        },
    ];
};

export const buildSecondaryLineTraces = (
    datasets: TypedPerfTableRow[][],
    getValue: (row: TypedPerfTableRow) => number | null,
    { valueHoverTemplate, yaxis, ...reportLabels }: SecondaryLineTraceOptions,
): SecondaryLineTraces => {
    const values = datasets.map((data) => data.map(getValue));

    return {
        traces: datasets.flatMap((data, dataIndex) =>
            buildLineTracesWithIsolatedMarkers({
                ...getReportTraceFields(data, dataIndex, reportLabels),
                y: values[dataIndex],
                yaxis,
                hovertemplate: getOperationHoverTemplate(valueHoverTemplate),
                marker: {
                    color: getSecondaryDataColours(dataIndex),
                },
            }),
        ),
        maxValue: getMaxValue(values.map((datasetValues) => getMaxFiniteValue(datasetValues))),
    };
};

export const buildUtilisationTraces = (
    datasets: TypedPerfTableRow[][],
    maxCores: number,
    reportLabels: ReportLabels,
): SecondaryLineTraces =>
    buildSecondaryLineTraces(datasets, (row) => getCoreUtilization(row, maxCores), {
        valueHoverTemplate: 'Utilization: %{y}',
        yaxis: 'y2',
        ...reportLabels,
    });

/**
 * One bar per operation, or, past `PERF_CHART_MAX_BAR_COLUMNS` operations, one bar per run of
 * consecutive operations holding the run's highest value. Every report on the chart bins onto
 * the same grid so their bars still group side by side.
 */
export const buildOperationBarTraces = (
    datasets: TypedPerfTableRow[][],
    getValue: (row: TypedPerfTableRow) => number | null,
    { valueHoverTemplate, ...reportLabels }: OperationBarTraceOptions,
): OperationBarTraces => {
    const maxOperationCount = getMaxDatasetLength(datasets);
    const operationsPerBar = getOperationBucketSize(maxOperationCount, PERF_CHART_MAX_BAR_COLUMNS);

    return {
        operationsPerBar,
        barsEnd: getBinnedBarsEnd(maxOperationCount, operationsPerBar),
        traces: datasets.map((data, dataIndex) => {
            const marker = { color: getPrimaryDataColours(dataIndex) };

            if (operationsPerBar === 1) {
                return {
                    ...getReportTraceFields(data, dataIndex, reportLabels),
                    y: data.map(getValue),
                    type: 'bar',
                    hovertemplate: getOperationHoverTemplate(valueHoverTemplate),
                    marker,
                } as Partial<PlotData>;
            }

            const binned = binOperationSeries(data.map(getValue), operationsPerBar);

            return {
                x: binned.x,
                y: binned.y,
                customdata: binned.operationRanges,
                ...getReportLabelFields(dataIndex, reportLabels),
                type: 'bar',
                hovertemplate: getBinnedOperationHoverTemplate(valueHoverTemplate),
                marker,
            } as Partial<PlotData>;
        }),
    };
};
