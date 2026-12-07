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
    getMarkerScatterType,
    getReportLabelFields,
    getReportTraceFields,
} from '../src/functions/perfChartTraces';
import { TypedPerfTableRow } from '../src/model/PerfTable';

vi.mock('../src/functions/isWebGlAvailable', () => ({ default: vi.fn(() => true) }));

const BASE_ONLY = { reportName: 'Base', comparisonReportList: null };

describe('getReportTraceFields', () => {
    const rows = [{}, {}, {}] as TypedPerfTableRow[];

    it.each<[number, string]>([
        [0, 'Base'],
        [1, 'Other'],
    ])("numbers the ops from 1, and names and groups report %i's traces after it", (dataIndex, name) => {
        expect(getReportTraceFields(rows, dataIndex, { reportName: 'Base', comparisonReportList: ['Other'] })).toEqual({
            x: [1, 2, 3],
            name,
            legendgroup: `group${dataIndex}`,
        });
    });
});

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

    // Alternating values and gaps isolate every value: 8,000 of them over 16,000 operations, so each
    // column covers 8 operations and holds 4 isolated values in the given order.
    it.each<[string, number[], number[], number[]]>([
        ['the high value first', [100, 50, 1, 50], [1, 5], [100, 1]],
        ['the low value first', [1, 50, 100, 50], [1, 5], [1, 100]],
        ['middling values around them', [50, 100, 50, 1], [3, 7], [100, 1]],
    ])(
        'past the column budget, keeps only the lowest and highest isolated value per column, with %s',
        (_label, columnValues, firstColumnX, firstColumnY) => {
            const y = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS * 8 }, (_, index) =>
                index % 2 === 1 ? null : columnValues[(index % 8) / 2],
            );
            const [, markers] = buildLineTracesWithIsolatedMarkers(line(y));
            const xs = markers.x as number[];

            expect(xs).toHaveLength(PERF_CHART_MAX_BAR_COLUMNS * 2);
            expect(new Set(markers.y as number[])).toEqual(new Set([1, 100]));
            expect(xs.slice(0, 2)).toEqual(firstColumnX);
            expect(markers.y?.slice(0, 2)).toEqual(firstColumnY);
            expect(xs.every((x, index) => index === 0 || x > xs[index - 1])).toBe(true);
            expect(markers.type).toBeUndefined();
        },
    );

    it('keeps one marker for a run whose isolated values are all equal, in operation order', () => {
        // 6,000 operations: columns of 3, each holding one or two isolated 5s.
        const y = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS * 3 }, (_, index) => (index % 2 === 0 ? 5 : null));
        const [, markers] = buildLineTracesWithIsolatedMarkers(line(y));
        const xs = markers.x as number[];

        expect(xs).toHaveLength(PERF_CHART_MAX_BAR_COLUMNS);
        expect(xs).toEqual([...xs].sort((a, b) => a - b));
    });

    it('keeps every isolated value up to the column budget', () => {
        const y = Array.from({ length: PERF_CHART_MAX_BAR_COLUMNS * 2 }, (_, index) => (index % 2 === 0 ? 1 : null));

        expect(buildLineTracesWithIsolatedMarkers(line(y))[1].x).toHaveLength(PERF_CHART_MAX_BAR_COLUMNS);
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
});

describe('buildUtilisationTraces', () => {
    it("plots each row's core utilisation against maxCores, on the second axis", () => {
        // 5 µs of a 10 µs op on 64 cores, with 128 available.
        const row = { pm_ideal_ns: 5_000, device_time: 10, cores: 64, available_cores: null } as TypedPerfTableRow;

        expect(buildUtilisationTraces([[row, row]], 128, BASE_ONLY)).toMatchObject({
            traces: [
                {
                    y: [1, 1],
                    yaxis: 'y2',
                    hovertemplate: '<b>%{data.name}</b><br />Operation: %{x}<br />Utilization: %{y}<extra></extra>',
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
