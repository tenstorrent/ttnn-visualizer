// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import type { PlotData } from 'plotly.js';
import { TypedPerfTableRow } from '../model/PerfTable';
import { getPrimaryDataColours, getSecondaryDataColours } from '../definitions/PerformancePlotColours';
import { MODEL_UTILIZATION_LABEL } from '../definitions/FigureSources';
import {
    OperationBinSummary,
    PERF_CHART_LINE_BIN_SUMMARY,
    PERF_CHART_MAX_BAR_COLUMNS,
    PERF_CHART_WEBGL_POINT_THRESHOLD,
} from '../definitions/PerformanceCharts';
import { OperationRange, binOperationSeries, getBarsEnd, getOperationBucketSize } from './binOperationSeries';
import isWebGlAvailable from './isWebGlAvailable';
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
    /** Which value a bar keeps once it covers a run of operations. */
    summary: OperationBinSummary;
}

export interface OperationBarTraces {
    traces: Partial<PlotData>[];
    /** 1 when every operation has its own bar. */
    operationsPerBar: number;
    /** The x the axis must reach to show the last bar whole; see `getBarsEnd`. */
    barsEnd: number;
}

interface SecondaryLineTraces {
    traces: Partial<PlotData>[];
    maxValue: number;
}

const hasValueAt = (values: (number | null)[], index: number) => isValidNumber(values[index]);

export const getOperationHoverTemplate = (valueHoverTemplate: string): string =>
    `<b>%{data.name}</b><br />Operation: %{x}<br />${valueHoverTemplate}<extra></extra>`;

export const getBinnedOperationHoverTemplate = (valueHoverTemplate: string, summary: OperationBinSummary): string =>
    `<b>%{data.name}</b><br />Operations: %{customdata[0]}–%{customdata[1]}<br />${valueHoverTemplate} (${summary})<extra></extra>`;

const getMaxDatasetLength = (datasets: unknown[][]): number =>
    datasets.reduce((max, data) => Math.max(max, data.length), 0);

export const getRowCores = (row: TypedPerfTableRow): number | null => row.cores;

/**
 * Above the threshold an SVG scatter costs a DOM node per point, so it draws through WebGL instead,
 * where the browser has it. Without WebGL the chart keeps its points on SVG, slow but readable.
 */
export const getMarkerScatterType = (datasets: unknown[][]): 'scatter' | 'scattergl' =>
    datasets.reduce((count, data) => count + data.length, 0) > PERF_CHART_WEBGL_POINT_THRESHOLD && isWebGlAvailable()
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

interface OperationSeriesFields {
    x: number[];
    y: (number | null)[];
    customdata?: OperationRange[];
    hovertemplate: string;
}

/**
 * Operations per column on a chart of these reports: its bars and the lines beside them share one
 * grid, sized from every report's operations together (see `getOperationBucketSize`).
 */
export const getChartOperationsPerColumn = (datasets: unknown[][]): number =>
    getOperationBucketSize(
        datasets.reduce((count, data) => count + data.length, 0),
        PERF_CHART_MAX_BAR_COLUMNS,
    );

/**
 * A report's x, y and hover, at one point per operation or, past the budget, one per run of
 * `operationsPerColumn` operations holding the run's `summary` value, centred on the run.
 */
const getOperationSeriesFields = (
    values: (number | null)[],
    operationsPerColumn: number,
    valueHoverTemplate: string,
    summary: OperationBinSummary,
): OperationSeriesFields => {
    if (operationsPerColumn === 1) {
        return {
            x: values.map((_value, index) => index + 1),
            y: values,
            hovertemplate: getOperationHoverTemplate(valueHoverTemplate),
        };
    }

    const { x, y, operationRanges } = binOperationSeries(values, operationsPerColumn, summary);

    return {
        x,
        y,
        customdata: operationRanges,
        hovertemplate: getBinnedOperationHoverTemplate(valueHoverTemplate, summary),
    };
};

// Plotly's lines mode draws nothing for a value with no neighbour on either side, so those values get a
// markers-only trace; it skips hover, since the line trace already hovers on them.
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
            mode: 'markers',
            yaxis: line.yaxis,
            legendgroup: line.legendgroup,
            showlegend: false,
            hoverinfo: 'skip',
            marker: { ...line.marker },
        },
    ];
};

/**
 * A line per report, at one point per operation or, past the column budget, one per run of operations
 * holding the run's highest value, on the same grid and centred like the bars it is drawn over, so the
 * chart's points stay bounded. See `PERF_CHART_LINE_BIN_SUMMARY` for why the highest.
 */
export const buildSecondaryLineTraces = (
    datasets: TypedPerfTableRow[][],
    getValue: (row: TypedPerfTableRow) => number | null,
    { valueHoverTemplate, yaxis, ...reportLabels }: SecondaryLineTraceOptions,
): SecondaryLineTraces => {
    const values = datasets.map((data) => data.map(getValue));
    const operationsPerColumn = getChartOperationsPerColumn(datasets);

    return {
        traces: values.flatMap((datasetValues, dataIndex) =>
            buildLineTracesWithIsolatedMarkers({
                ...getOperationSeriesFields(
                    datasetValues,
                    operationsPerColumn,
                    valueHoverTemplate,
                    PERF_CHART_LINE_BIN_SUMMARY,
                ),
                ...getReportLabelFields(dataIndex, reportLabels),
                yaxis,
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
        valueHoverTemplate: `${MODEL_UTILIZATION_LABEL}: %{y}`,
        yaxis: 'y2',
        ...reportLabels,
    });

/**
 * One bar per operation, or, past `PERF_CHART_MAX_BAR_COLUMNS` operations across every report, one
 * bar per run of consecutive operations holding the run's highest or lowest value. Every report on
 * the chart bins onto the same grid so their bars still group side by side.
 */
export const buildOperationBarTraces = (
    datasets: TypedPerfTableRow[][],
    getValue: (row: TypedPerfTableRow) => number | null,
    { valueHoverTemplate, summary, ...reportLabels }: OperationBarTraceOptions,
): OperationBarTraces => {
    const operationsPerBar = getChartOperationsPerColumn(datasets);

    return {
        operationsPerBar,
        barsEnd: getBarsEnd(getMaxDatasetLength(datasets), operationsPerBar),
        traces: datasets.map(
            (data, dataIndex): Partial<PlotData> => ({
                ...getOperationSeriesFields(data.map(getValue), operationsPerBar, valueHoverTemplate, summary),
                ...getReportLabelFields(dataIndex, reportLabels),
                type: 'bar',
                marker: { color: getPrimaryDataColours(dataIndex) },
            }),
        ),
    };
};
