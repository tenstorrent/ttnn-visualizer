// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import type { Layout, LayoutAxis, PlotData } from 'plotly.js';
import { ReactElement } from 'react';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import PerformanceChartsTab from '../src/components/performance/PerformanceChartsTab';
import PerfCoreCountUtilizationChart from '../src/components/performance/PerfCoreCountUtilizationChart';
import PerfOperationKernelUtilizationChart from '../src/components/performance/PerfOperationKernelUtilizationChart';
import PerfKernelDurationUtilizationChart from '../src/components/performance/PerfKernelDurationUtilizationChart';
import { PERF_DURATION_HISTOGRAM_ACTIVE_REPORT_SUBTITLE } from '../src/definitions/PerfDurationHistogram';
import { Marker, MarkerColours } from '../src/definitions/PerfTable';
import { PERF_CHART_GROUP_LABELS, PerfChartGroup, PerfChartId } from '../src/definitions/PerformanceCharts';
import { TEST_IDS } from '../src/definitions/TestIds';
import { getOperationTypesChartId } from '../src/functions/buildChartIndexEntries';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { activePerformanceReportAtom, comparisonPerformanceReportListAtom } from '../src/store/app';
import { AtomProviderInitialValues } from './helpers/atomProvider';
import { TestProviders } from './helpers/TestProviders';
import { makeTypedPerfRow } from './helpers/perfRowFixtures';

vi.mock('../src/functions/recordEvent', () => ({ default: vi.fn() }));
vi.mock('../src/hooks/usePrefilterPerfTableByOpCode', () => ({ usePrefilterPerfTableByOpCode: () => vi.fn() }));
vi.mock('../src/hooks/useScrollSpy', () => ({ useScrollSpy: () => ({ activeId: null, sectionsInView: [] }) }));
vi.mock('../src/components/performance/PerfChartFilter', () => ({ default: () => null }));
vi.mock('../src/hooks/useAPI', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../src/hooks/useAPI')>()),
    usePerfMeta: () => ({ data: undefined }),
}));

// The tab draws no measured utilization (hardware counters live in Operation details), so every mention is the model's.
const MODEL_UTILIZATION_NAME = /performance-model utili[sz]ation/gi;
const hasBareUtilization = (text: string): boolean => /utili[sz]ation/i.test(text.replace(MODEL_UTILIZATION_NAME, ''));
const MODEL_UTILIZATION_AXIS_TITLE = 'Performance-Model Utilization (%)';
const MODEL_UTILIZATION_HOVER = 'Performance-model utilization: %{y}';

const DEVICE_TIME = 'Device time from device-profiler timing';
const KERNEL_DURATION = 'Device kernel duration from device-profiler timing';
const CORE_COUNT = 'Core count from op metadata';
const OP_TYPE = 'Op type from op metadata';
const IDEAL_TIME = "Ideal time from tt-metal's performance model";
const MODEL_UTILIZATION =
    "Performance-model utilization: ideal time (tt-metal's performance model) ÷ device kernel duration (device-profiler timing) × available cores ÷ used cores";

// Matmul and conv each draw these four charts, under these titles.
const OP_GROUP_TITLES = {
    coreCount: 'Core Count + Performance-Model Utilization',
    deviceTime: 'Device Time + Ideal Time',
    kernelDuration: 'Device Kernel Duration + Performance-Model Utilization',
    vsKernelDuration: 'Performance-Model Utilization vs Device Kernel Duration',
};

const opGroupCharts = ([coreCount, deviceTime, kernelDuration, vsKernelDuration]: PerfChartId[]) => [
    { frameId: coreCount, title: OP_GROUP_TITLES.coreCount, source: `${CORE_COUNT} · ${MODEL_UTILIZATION}` },
    { frameId: deviceTime, title: OP_GROUP_TITLES.deviceTime, source: `${DEVICE_TIME} · ${IDEAL_TIME}` },
    {
        frameId: kernelDuration,
        title: OP_GROUP_TITLES.kernelDuration,
        source: `${KERNEL_DURATION} · ${MODEL_UTILIZATION}`,
    },
    {
        frameId: vsKernelDuration,
        title: OP_GROUP_TITLES.vsKernelDuration,
        source: `${MODEL_UTILIZATION} · ${KERNEL_DURATION}`,
    },
];

const OPERATION_TYPES_CHART = {
    frameId: getOperationTypesChartId('active'),
    title: 'Operation Types',
    source: OP_TYPE,
};

// Every chart on the tab in page order: the title the page and the menu give it, and its source line.
const CHARTS: { frameId: string; title: string; source: string }[] = [
    {
        frameId: PerfChartId.OpDurationHistogram,
        title: 'Op Duration Distribution',
        source: `${DEVICE_TIME} · ${OP_TYPE}`,
    },
    {
        frameId: PerfChartId.OpCountVsRuntime,
        title: 'Operation Count vs Device Time',
        source: `${OP_TYPE} · ${DEVICE_TIME}`,
    },
    {
        frameId: PerfChartId.CoreCountKernelRuntime,
        title: 'Core Count + Device Kernel Runtime',
        source: `${CORE_COUNT} · ${KERNEL_DURATION}`,
    },
    {
        frameId: PerfChartId.KernelDurationVsCoreCount,
        title: 'Device Kernel Duration vs Core Count',
        source: `${KERNEL_DURATION} · ${CORE_COUNT}`,
    },
    OPERATION_TYPES_CHART,
    ...opGroupCharts([
        PerfChartId.MatmulCoreCountUtilization,
        PerfChartId.MatmulDeviceTime,
        PerfChartId.MatmulKernelDurationUtilization,
        PerfChartId.MatmulUtilizationVsKernelDuration,
    ]),
    ...opGroupCharts([
        PerfChartId.ConvCoreCountUtilization,
        PerfChartId.ConvDeviceTime,
        PerfChartId.ConvKernelDurationUtilization,
        PerfChartId.ConvUtilizationVsKernelDuration,
    ]),
];

// A modelled ideal time on every row, so each ratio has a value to plot.
const opRow = (id: number, rawOpCode: string, cores: number, deviceTimeUs: number) =>
    makeTypedPerfRow({
        id,
        raw_op_code: rawOpCode,
        op_code: rawOpCode,
        cores,
        device_time: deviceTimeUs,
        pm_ideal_ns: 5_000,
    });

const MATMUL_ROWS = [opRow(1, 'MatmulDeviceOperation', 64, 10), opRow(2, 'MatmulDeviceOperation', 32, 20)];
const ROWS: TypedPerfTableRow[] = [
    ...MATMUL_ROWS,
    opRow(3, 'Conv2dDeviceOperation', 64, 40),
    opRow(4, 'BinaryDeviceOperation', 8, 2),
];

const OP_CODES: Marker[] = [...new Set(ROWS.map((row) => row.raw_op_code))].map((opCode, index) => ({
    opCode,
    colour: MarkerColours[index],
}));

const ACTIVE_REPORT: AtomProviderInitialValues = [
    [activePerformanceReportAtom, { path: 'report-a', reportName: 'report-a' }],
];
const WITH_COMPARISON_REPORT: AtomProviderInitialValues = [
    ...ACTIVE_REPORT,
    [comparisonPerformanceReportListAtom, ['report-b']],
];

const renderChartsTab = (initialAtomValues = ACTIVE_REPORT, comparisonData?: TypedPerfTableRow[][]) =>
    render(
        <TestProviders initialAtomValues={initialAtomValues}>
            <PerformanceChartsTab
                filteredPerfData={ROWS}
                filteredComparisonData={comparisonData}
                enrichedData={ROWS}
                enrichedComparisonData={comparisonData}
                selectedOpCodes={OP_CODES}
                opCodeOptions={OP_CODES}
                updateOpCodes={vi.fn()}
            />
        </TestProviders>,
    );

const getFrame = (frameId: string): HTMLElement => {
    const frame = document.getElementById(frameId);

    if (frame === null) {
        throw new Error(`no chart frame ${frameId}`);
    }

    return frame;
};

// The charts in CHARTS, plus the comparison report's own Operation Types chart.
const COMPARISON_CHARTS = [...CHARTS, { ...OPERATION_TYPES_CHART, frameId: getOperationTypesChartId('comparison-0') }];

// In a comparison these charts say which report they plot, in a subtitle that names the figure with its title.
const COMPARISON_SUBTITLES: Partial<Record<string, string>> = {
    [PerfChartId.OpDurationHistogram]: PERF_DURATION_HISTOGRAM_ACTIVE_REPORT_SUBTITLE,
    [getOperationTypesChartId('active')]: 'report-a',
    [getOperationTypesChartId('comparison-0')]: 'report-b',
};

const getExpectedChart = (frameId: string) => {
    const chart = COMPARISON_CHARTS.find((candidate) => candidate.frameId === frameId);

    if (chart === undefined) {
        throw new Error(`no expected chart for frame ${frameId}`);
    }

    return chart;
};

const getAxisTitle = (axis: Partial<LayoutAxis> | undefined): string =>
    (typeof axis?.title === 'string' ? axis.title : axis?.title?.text) ?? '';

const getPlots = () => getPlotInstances() as unknown as { data: Partial<PlotData>[]; layout: Partial<Layout> }[];

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

describe('the Charts tab', () => {
    it('titles every chart and says where each figure it plots comes from', () => {
        renderChartsTab();

        // One render for the whole table; a mismatch still shows as a diff on that chart's row.
        expect(
            CHARTS.map(({ frameId }) => ({
                frameId,
                title: within(getFrame(frameId)).getByRole('heading', { level: 3 }).textContent,
                source: within(getFrame(frameId)).getByTestId(TEST_IDS.PERF_CHART_SOURCE).textContent,
            })),
        ).toEqual(CHARTS);
    });

    it('lists each chart in the menu under the title the page gives it', () => {
        renderChartsTab();
        fireEvent.click(screen.getByRole('button', { name: 'Jump to chart' }));

        expect(screen.getAllByRole('menuitem').map((item) => item.textContent)).toEqual(
            CHARTS.map(({ title }) => title),
        );
    });

    it('never shows the performance-model ratio as bare utilization in text, axes or hover readouts', () => {
        renderChartsTab();
        fireEvent.click(screen.getByRole('button', { name: 'Jump to chart' }));

        const plots = getPlots();
        const axisTitles = plots.flatMap(({ layout }) =>
            [layout.xaxis, layout.yaxis, layout.yaxis2].map((axis) => getAxisTitle(axis)),
        );
        const hoverTemplates = plots.flatMap(({ data }) => data.map((trace) => String(trace.hovertemplate ?? '')));

        expect(hasBareUtilization(document.body.textContent ?? '')).toBe(false);
        expect([...axisTitles, ...hoverTemplates].filter(hasBareUtilization)).toEqual([]);
        expect(axisTitles).toContain(MODEL_UTILIZATION_AXIS_TITLE);
        expect(hoverTemplates.some((template) => template.includes(MODEL_UTILIZATION_HOVER))).toBe(true);
    });

    it("names the sources on each report's charts in a comparison", () => {
        renderChartsTab(WITH_COMPARISON_REPORT, [ROWS]);

        const histogramText = getFrame(PerfChartId.OpDurationHistogram).textContent ?? '';
        const subtitleIndex = histogramText.indexOf(PERF_DURATION_HISTOGRAM_ACTIVE_REPORT_SUBTITLE);

        expect(subtitleIndex).toBeGreaterThan(-1);
        expect(histogramText.indexOf(`${DEVICE_TIME} · ${OP_TYPE}`)).toBeGreaterThan(subtitleIndex);
        [getOperationTypesChartId('active'), getOperationTypesChartId('comparison-0')].forEach((frameId) =>
            expect(within(getFrame(frameId)).getByTestId(TEST_IDS.PERF_CHART_SOURCE).textContent).toBe(OP_TYPE),
        );
    });

    it.each<{
        reports: string;
        renderTab: () => void;
        charts: typeof COMPARISON_CHARTS;
        subtitles: Partial<Record<string, string>>;
    }>([
        { reports: 'a single report', renderTab: () => renderChartsTab(), charts: CHARTS, subtitles: {} },
        {
            reports: 'a comparison',
            renderTab: () => renderChartsTab(WITH_COMPARISON_REPORT, [ROWS]),
            charts: COMPARISON_CHARTS,
            subtitles: COMPARISON_SUBTITLES,
        },
    ])(
        'names each plot by its title and any report subtitle, and describes it by its source line, in $reports',
        ({ renderTab, charts, subtitles }) => {
            renderTab();

            const figures = [...document.querySelectorAll<HTMLElement>('.chart-container')].map((frame) => {
                const figure = within(frame).getByRole('figure');
                const { title, source } = getExpectedChart(frame.id);
                const subtitle = subtitles[frame.id];

                expect(figure).toHaveAccessibleName(subtitle === undefined ? title : `${title} ${subtitle}`);
                expect(figure).toHaveAccessibleDescription(source);

                return figure;
            });

            expect(figures).toHaveLength(charts.length);
            // Each chart's own ids, so no plot is named or described by another chart's lines.
            expect(new Set(figures.map((figure) => figure.getAttribute('aria-labelledby'))).size).toBe(figures.length);
            expect(new Set(figures.map((figure) => figure.getAttribute('aria-describedby'))).size).toBe(figures.length);
        },
    );

    it('tells the matmul and conv plots apart by their group heading, as both groups draw the same four charts', () => {
        renderChartsTab();

        const headingsAndFigures = [...document.querySelectorAll<HTMLElement>('h2, [role="figure"]')];
        const getGroupHeading = (figure: HTMLElement) =>
            headingsAndFigures
                .slice(0, headingsAndFigures.indexOf(figure))
                .reverse()
                .find((element) => element.tagName === 'H2')?.textContent;

        Object.values(OP_GROUP_TITLES).forEach((title) =>
            expect(screen.getAllByRole('figure', { name: title }).map(getGroupHeading)).toEqual([
                PERF_CHART_GROUP_LABELS[PerfChartGroup.MATMUL],
                PERF_CHART_GROUP_LABELS[PerfChartGroup.CONV],
            ]),
        );
    });
});

describe.each<{ title: string; renderChart: () => ReactElement; ratioAxis: 'yaxis' | 'yaxis2' }>([
    {
        title: 'Core Count + Performance-Model Utilization',
        renderChart: () => (
            <PerfCoreCountUtilizationChart
                datasets={[MATMUL_ROWS]}
                maxCores={64}
                chartId={PerfChartId.MatmulCoreCountUtilization}
            />
        ),
        ratioAxis: 'yaxis2',
    },
    {
        title: 'Device Kernel Duration + Performance-Model Utilization',
        renderChart: () => (
            <PerfOperationKernelUtilizationChart
                datasets={[MATMUL_ROWS]}
                maxCores={64}
                chartId={PerfChartId.MatmulKernelDurationUtilization}
            />
        ),
        ratioAxis: 'yaxis2',
    },
    {
        title: 'Performance-Model Utilization vs Device Kernel Duration',
        renderChart: () => (
            <PerfKernelDurationUtilizationChart
                datasets={[MATMUL_ROWS]}
                maxCores={64}
                chartId={PerfChartId.MatmulUtilizationVsKernelDuration}
            />
        ),
        ratioAxis: 'yaxis',
    },
])('$title', ({ title, renderChart, ratioAxis }) => {
    it('names the ratio after the performance model on its axis and in its hover readout', () => {
        render(<TestProviders>{renderChart()}</TestProviders>);

        expect(screen.getByRole('heading', { level: 3 })).toHaveTextContent(title);

        const { data, layout } = getPlots()[0];
        const ratioYAxis = ratioAxis === 'yaxis2' ? 'y2' : 'y';
        const ratioHoverTemplates = data
            .filter((trace) => (trace.yaxis ?? 'y') === ratioYAxis && trace.hovertemplate !== undefined)
            .map((trace) => String(trace.hovertemplate));

        expect(getAxisTitle(layout[ratioAxis])).toBe(MODEL_UTILIZATION_AXIS_TITLE);
        expect(ratioHoverTemplates.length).toBeGreaterThan(0);
        ratioHoverTemplates.forEach((template) => expect(template).toContain(MODEL_UTILIZATION_HOVER));
    });
});
