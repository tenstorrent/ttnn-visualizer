// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it, vi } from 'vitest';
import { getPrimaryDataColours, getSecondaryDataColours } from '../src/definitions/PerformancePlotColours';
import {
    OperationBinSummary,
    PERF_CHART_MAX_BAR_COLUMNS,
    PERF_CHART_WEBGL_POINT_THRESHOLD,
} from '../src/definitions/PerformanceCharts';
import isWebGlAvailable from '../src/functions/isWebGlAvailable';
import {
    buildLineTracesWithIsolatedMarkers,
    buildOperationBarTraces,
    buildSecondaryLineTraces,
    buildUtilisationTraces,
    getChartOperationsPerColumn,
    getMarkerScatterType,
    getReportLabelFields,
} from '../src/functions/perfChartTraces';
import { TypedPerfTableRow } from '../src/model/PerfTable';

vi.mock('../src/functions/isWebGlAvailable', () => ({ default: vi.fn(() => true) }));

const BASE_ONLY = { reportName: 'Base', comparisonReportList: null };

describe('getReportLabelFields', () => {
    it('names and groups a report without plotting its operations', () => {
        expect(getReportLabelFields(1, { reportName: 'Base', comparisonReportList: ['Other'] })).toEqual({
            name: 'Other',
            legendgroup: 'group1',
        });
    });
});

describe('buildLineTracesWithIsolatedMarkers', () => {
    const line = (y: (number | null)[]) => ({
        x: y.map((_value, index) => index + 1),
        y,
        yaxis: 'y2',
        legendgroup: 'group0',
        marker: { color: 'red' },
    });

    it.each<[string, (number | null)[]]>([
        ['no gaps', [1, 2, 3]],
        ['runs of two or more values between the gaps', [1, 2, null, 3, 4]],
        ['no values at all', [null, null]],
        ['a single gap and nothing else', [null]],
    ])('returns the line alone with %s', (_, y) => {
        const trace = line(y);

        expect(buildLineTracesWithIsolatedMarkers(trace)).toEqual([trace]);
    });

    it('marks each value with no neighbour, at either end too', () => {
        const [, markers] = buildLineTracesWithIsolatedMarkers(line([5, null, 6, null, null, 7]));

        expect(markers).toMatchObject({ x: [1, 3, 6], y: [5, 6, 7], mode: 'markers' });
    });

    it('marks the only value of a one-value series', () => {
        const [, markers] = buildLineTracesWithIsolatedMarkers(line([5]));

        expect(markers).toMatchObject({ x: [1], y: [5], mode: 'markers' });
    });

    it('reads NaN as a gap, as Plotly does', () => {
        const [, markers] = buildLineTracesWithIsolatedMarkers(line([NaN, 4, NaN]));

        expect(markers).toMatchObject({ x: [2], y: [4] });
    });

    it("keeps the markers in the line's axis, legend group and colour, with no legend entry or hover", () => {
        const [, markers] = buildLineTracesWithIsolatedMarkers(line([null, 4, null]));

        expect(markers).toEqual({
            x: [2],
            y: [4],
            mode: 'markers',
            yaxis: 'y2',
            legendgroup: 'group0',
            showlegend: false,
            hoverinfo: 'skip',
            marker: { color: 'red' },
        });
    });
});

describe('buildSecondaryLineTraces', () => {
    const rows = (values: (number | null)[]) =>
        values.map((value) => ({ pm_ideal_ns: value }) as unknown as TypedPerfTableRow);
    const getIdealTime = (row: TypedPerfTableRow) => row.pm_ideal_ns;
    const OPTIONS = { valueHoverTemplate: 'Ideal time: %{y} ns', yaxis: 'y2', ...BASE_ONLY };

    it('builds a line per report, named, grouped and coloured after its report', () => {
        const { traces } = buildSecondaryLineTraces([rows([1, 2]), rows([3, 4, 5])], getIdealTime, {
            ...OPTIONS,
            comparisonReportList: ['Other'],
        });

        expect(traces).toEqual(
            [
                { name: 'Base', x: [1, 2], y: [1, 2] },
                { name: 'Other', x: [1, 2, 3], y: [3, 4, 5] },
            ].map((expected, dataIndex) => ({
                ...expected,
                yaxis: 'y2',
                hovertemplate: '<b>%{data.name}</b><br />Operation: %{x}<br />Ideal time: %{y} ns<extra></extra>',
                legendgroup: `group${dataIndex}`,
                marker: { color: getSecondaryDataColours(dataIndex) },
            })),
        );
    });

    it('gives the largest known value across every report', () => {
        const { maxValue } = buildSecondaryLineTraces([rows([2, null]), rows([null, 7, 3])], getIdealTime, OPTIONS);

        expect(maxValue).toBe(7);
    });

    it.each<[string, TypedPerfTableRow[][]]>([
        ['no value is known', [rows([null, null])]],
        ['there are no reports', []],
    ])('gives -Infinity when %s', (_, datasets) => {
        expect(buildSecondaryLineTraces(datasets, getIdealTime, OPTIONS).maxValue).toBe(-Infinity);
    });

    it('leaves the line and its markers on the default axis when none is given', () => {
        const { traces } = buildSecondaryLineTraces([rows([null, 4, null])], getIdealTime, {
            valueHoverTemplate: 'Ideal time: %{y} ns',
            ...BASE_ONLY,
        });

        expect(traces).toHaveLength(2);
        expect(traces.map((trace) => trace.yaxis)).toEqual([undefined, undefined]);
    });

    it('past the column budget, keeps the highest of each run, centred on the bars of the same grid', () => {
        const values = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS * 2 + 1 }, (_, index) => index % 7);
        const {
            traces: [line],
            maxValue,
        } = buildSecondaryLineTraces([rows(values)], getIdealTime, OPTIONS);
        const {
            traces: [bars],
        } = buildOperationBarTraces([rows(values)], getIdealTime, {
            valueHoverTemplate: 'Ideal time: %{y} ns',
            summary: OperationBinSummary.HIGHEST,
            ...BASE_ONLY,
        });

        expect(line.x).toHaveLength(Math.ceil(values.length / 3));
        expect(line.x).toEqual(bars.x);
        expect(line.y?.slice(0, 3)).toEqual([2, 5, 6]);
        expect(line.customdata?.slice(0, 2)).toEqual([
            [1, 3],
            [4, 6],
        ]);
        expect(line.hovertemplate).toBe(
            '<b>%{data.name}</b><br />Operations: %{customdata[0]}–%{customdata[1]}<br />Ideal time: %{y} ns (highest)<extra></extra>',
        );
        expect(maxValue).toBe(6);
    });

    it('keeps every report within the budget, its isolated-value markers too', () => {
        // Alternating values and gaps isolate every value of a report at one point per operation.
        const sparse = rows(Array.from({ length: 100_000 }, (_, index) => (index % 2 === 0 ? index : null)));
        const { traces } = buildSecondaryLineTraces([sparse, sparse], getIdealTime, OPTIONS);
        const pointCount = traces.reduce((count, trace) => count + trace.x!.length, 0);

        // A line and at most as many markers per report, each a ceiling of the shared grid.
        expect(pointCount).toBeLessThanOrEqual(2 * (PERF_CHART_MAX_BAR_COLUMNS + 2));
    });

    it("bins a short comparison onto the long report's grid, on its own bars", () => {
        const datasets = [rows(Array(PERF_CHART_MAX_BAR_COLUMNS * 2).fill(1)), rows([1, 2, 3])];
        const lines = buildSecondaryLineTraces(datasets, getIdealTime, OPTIONS).traces;
        const bars = buildOperationBarTraces(datasets, getIdealTime, {
            valueHoverTemplate: 'Ideal time: %{y} ns',
            summary: OperationBinSummary.HIGHEST,
            ...BASE_ONLY,
        }).traces;

        expect(lines[1].x).toEqual(bars[1].x);
        // 4,003 operations put 3 in each column, so the comparison's 3 share one point.
        expect(lines[1]).toMatchObject({ x: [2], y: [3], customdata: [[1, 3]] });
    });

    it('still marks a value left isolated once binned', () => {
        const values = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS * 2 }, (_, index) =>
            index === 2 || index === 3 ? 9 : null,
        );
        const [line, markers] = buildSecondaryLineTraces([rows(values)], getIdealTime, OPTIONS).traces;

        expect(line.y?.slice(0, 3)).toEqual([null, 9, null]);
        expect(markers).toMatchObject({ x: [3.5], y: [9], mode: 'markers' });
    });
});

describe('getChartOperationsPerColumn', () => {
    it.each<{ name: string; lengths: number[]; expected: number }>([
        { name: 'a report within the budget', lengths: [PERF_CHART_MAX_BAR_COLUMNS], expected: 1 },
        { name: 'reports that together pass the budget', lengths: [1_500, 1_500], expected: 2 },
        { name: 'no reports', lengths: [], expected: 1 },
    ])('gives $name $expected operations per column', ({ lengths, expected }) => {
        expect(getChartOperationsPerColumn(lengths.map((length) => Array(length)))).toBe(expected);
    });
});

describe('buildUtilisationTraces', () => {
    it("plots each row's performance-model utilization against maxCores, on the second axis", () => {
        // 5 µs of a 10 µs op on 64 cores, with 128 available.
        const row = { pm_ideal_ns: 5_000, device_time: 10, cores: 64, available_cores: null } as TypedPerfTableRow;

        expect(buildUtilisationTraces([[row, row]], 128, BASE_ONLY)).toMatchObject({
            traces: [
                {
                    y: [1, 1],
                    yaxis: 'y2',
                    hovertemplate:
                        '<b>%{data.name}</b><br />Operation: %{x}<br />Performance-model utilization: %{y}<extra></extra>',
                },
            ],
            maxValue: 1,
        });
    });
});

describe('buildOperationBarTraces', () => {
    const rows = (values: (number | null)[]) => values.map((cores) => ({ cores }) as TypedPerfTableRow);
    const getCores = (row: TypedPerfTableRow) => row.cores;
    const OPTIONS = { valueHoverTemplate: 'Cores: %{y}', summary: OperationBinSummary.HIGHEST, ...BASE_ONLY };

    it('draws a bar per operation up to the column budget, as before', () => {
        const values = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS }, (_, index) => index);
        const { traces, operationsPerBar, barsEnd } = buildOperationBarTraces([rows(values)], getCores, OPTIONS);

        expect(operationsPerBar).toBe(1);
        expect(barsEnd).toBe(PERF_CHART_MAX_BAR_COLUMNS + 0.5);
        expect(traces).toEqual([
            {
                x: values.map((_, index) => index + 1),
                y: values,
                name: 'Base',
                legendgroup: 'group0',
                type: 'bar',
                hovertemplate: '<b>%{data.name}</b><br />Operation: %{x}<br />Cores: %{y}<extra></extra>',
                marker: { color: getPrimaryDataColours(0) },
            },
        ]);
    });

    it('past the budget, bins every report onto one grid of highest values', () => {
        const longer = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS * 2 + 1 }, (_, index) => index % 7);
        const shorter = Array.from({ length: 5 }, () => 1);
        const { traces, operationsPerBar, barsEnd } = buildOperationBarTraces([rows(longer), rows(shorter)], getCores, {
            ...OPTIONS,
            comparisonReportList: ['Other'],
        });

        expect(operationsPerBar).toBe(3);
        expect(barsEnd).toBe(4002.5);
        expect(traces[0].x).toHaveLength(Math.ceil(longer.length / 3));
        expect(traces[0].y?.slice(0, 3)).toEqual([2, 5, 6]);
        expect(traces[0].customdata?.slice(0, 2)).toEqual([
            [1, 3],
            [4, 6],
        ]);
        expect(traces[1]).toMatchObject({
            x: [2, 5],
            y: [1, 1],
            customdata: [
                [1, 3],
                [4, 5],
            ],
            name: 'Other',
        });
        traces.forEach((trace, dataIndex) =>
            expect(trace).toMatchObject({
                type: 'bar',
                legendgroup: `group${dataIndex}`,
                hovertemplate:
                    '<b>%{data.name}</b><br />Operations: %{customdata[0]}–%{customdata[1]}<br />Cores: %{y} (highest)<extra></extra>',
                marker: { color: getPrimaryDataColours(dataIndex) },
            }),
        );
    });

    it('keeps the lowest value of each run when asked, and says so on hover', () => {
        const values = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS * 2 }, (_, index) => (index === 1 ? 1 : 64));
        const {
            traces: [bars],
        } = buildOperationBarTraces([rows(values)], getCores, { ...OPTIONS, summary: OperationBinSummary.LOWEST });

        expect(bars.y?.slice(0, 2)).toEqual([1, 64]);
        expect(bars.hovertemplate).toContain('Cores: %{y} (lowest)');
    });

    it('sizes the bars from every report, so a short first report still bins with a long comparison', () => {
        const { traces, operationsPerBar, barsEnd } = buildOperationBarTraces(
            [rows(Array(1_500).fill(1)), rows(Array(100_000).fill(1))],
            getCores,
            OPTIONS,
        );

        expect(operationsPerBar).toBe(51);
        expect(traces.map((trace) => trace.x?.length)).toEqual([30, 1961]);
        expect(barsEnd).toBe(1961 * 51 + 0.5);
    });

    it('keeps the budget per chart, not per report', () => {
        const { traces } = buildOperationBarTraces(
            Array.from({ length: 4 }, () => rows(Array(100_000).fill(1))),
            getCores,
            OPTIONS,
        );
        const barCount = traces.reduce((count, trace) => count + trace.x!.length, 0);

        // A ceiling per report can add one bar each past the budget.
        expect(barCount).toBeLessThanOrEqual(PERF_CHART_MAX_BAR_COLUMNS + traces.length);
    });
});

describe('buildOperationBarTraces with no reports', () => {
    it('draws nothing', () => {
        expect(
            buildOperationBarTraces([], (row) => row.cores, {
                valueHoverTemplate: 'Cores: %{y}',
                summary: OperationBinSummary.HIGHEST,
                ...BASE_ONLY,
            }),
        ).toMatchObject({ traces: [], operationsPerBar: 1 });
    });
});

describe('getMarkerScatterType', () => {
    const points = (count: number) => Array.from({ length: count }, () => ({}));

    it.each<[string, string, unknown[][]]>([
        ['no points', 'scatter', []],
        ['points up to the threshold', 'scatter', [points(PERF_CHART_WEBGL_POINT_THRESHOLD)]],
        ['points past the threshold', 'scattergl', [points(PERF_CHART_WEBGL_POINT_THRESHOLD + 1)]],
        [
            'reports that together pass the threshold',
            'scattergl',
            [points(PERF_CHART_WEBGL_POINT_THRESHOLD), points(1)],
        ],
    ])('draws %s as %s', (_label, expected, datasets) => {
        expect(getMarkerScatterType(datasets)).toBe(expected);
    });

    it('stays on SVG past the threshold where the browser has no WebGL', () => {
        vi.mocked(isWebGlAvailable).mockReturnValueOnce(false);

        expect(getMarkerScatterType([points(PERF_CHART_WEBGL_POINT_THRESHOLD + 1)])).toBe('scatter');
    });
});
