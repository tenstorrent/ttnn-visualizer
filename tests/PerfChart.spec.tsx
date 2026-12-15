// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import type { Layout, PlotData } from 'plotly.js';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { firePlotAnnotationClick, firePlotClick, getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import PerfChart from '../src/components/performance/PerfChart';
import {
    PERF_CHART_LABELS,
    PERF_CHART_SOURCES,
    PERF_CHART_TABLE_FILTER_HINT,
    PerfChartId,
} from '../src/definitions/PerformanceCharts';
import {
    NS_AXIS_HOVER_FORMAT,
    NS_AXIS_TICK_FORMAT,
    PerfPieChartLayout,
    PlotConfiguration,
    getNsAxisConfig,
    getPerfChartLayout,
} from '../src/definitions/PlotConfigurations';
import { TEST_IDS } from '../src/definitions/TestIds';

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

const barData = [{ type: 'bar', x: ['a'], y: [1] } as Partial<PlotData>];
const baseLayout = getPerfChartLayout();
const TEST_CHART_ID = PerfChartId.OpCountVsRuntime;
/** Module scope so re-render tests can vary one input at a time; an inline literal is never stable. */
const stableConfiguration: PlotConfiguration = { yAxis: { title: { text: 'Time (ns)' } } };

describe('PerfChart', () => {
    it('forwards onPlotClick to Plot and shows the table-filter hint when clickable', () => {
        const onPlotClick = vi.fn();

        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{}}
                onPlotClick={onPlotClick}
            />,
        );

        expect(screen.getAllByTestId(TEST_IDS.PERF_CHART_HINT).map((hint) => hint.textContent)).toEqual([
            PERF_CHART_TABLE_FILTER_HINT,
        ]);

        firePlotClick({ points: [{ customdata: 'Matmul' }] } as never);
        expect(onPlotClick).toHaveBeenCalledTimes(1);
    });

    it('does not show the hint when the chart is not clickable', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{}}
            />,
        );

        expect(screen.queryAllByTestId(TEST_IDS.PERF_CHART_HINT)).toHaveLength(0);
    });

    it('renders subtitle when provided', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                subtitle={<p>active-report</p>}
                chartData={barData}
                configuration={{}}
            />,
        );

        expect(screen.getByText('active-report')).toBeInTheDocument();
    });

    it('shows its source line after the title and subtitle, ahead of the hints', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                subtitle={<p>active-report</p>}
                chartData={barData}
                configuration={{}}
                onPlotClick={vi.fn()}
            />,
        );

        const sourceLine = screen.getByTestId(TEST_IDS.PERF_CHART_SOURCE);
        const frameLines = [...(sourceLine.parentElement?.children ?? [])];
        const sourceIndex = frameLines.indexOf(sourceLine);

        expect(sourceLine).toHaveTextContent(PERF_CHART_SOURCES[TEST_CHART_ID]);
        expect(frameLines.findIndex((line) => line.contains(screen.getByText('active-report')))).toBe(sourceIndex - 1);
        expect(frameLines.indexOf(screen.getByTestId(TEST_IDS.PERF_CHART_HINT))).toBe(sourceIndex + 1);
    });

    it.each<{ name: string; id?: string; frameId: string }>([
        { name: 'its chart id', frameId: TEST_CHART_ID },
        { name: 'the id it is given', id: 'perf-chart-test-frame', frameId: 'perf-chart-test-frame' },
    ])('looks its title and source line up by chart id, with $name as its DOM id', ({ id, frameId }) => {
        const { container } = render(
            <PerfChart
                chartId={TEST_CHART_ID}
                id={id}
                chartData={barData}
                configuration={{}}
            />,
        );

        expect(screen.getByRole('heading', { level: 3 })).toHaveTextContent(PERF_CHART_LABELS[TEST_CHART_ID]);
        expect(screen.getByTestId(TEST_IDS.PERF_CHART_SOURCE)).toHaveTextContent(PERF_CHART_SOURCES[TEST_CHART_ID]);
        expect(container.firstElementChild).toHaveAttribute('id', frameId);
    });

    it.each<{ name: string; subtitle: ReactNode }>([
        { name: 'no subtitle', subtitle: undefined },
        { name: 'a null subtitle', subtitle: null },
        { name: 'an empty subtitle', subtitle: '' },
        { name: 'a false subtitle', subtitle: false },
        { name: 'an empty array subtitle', subtitle: [] },
    ])('labels its figure by its title alone, and draws no subtitle, given $name', ({ subtitle }) => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                subtitle={subtitle}
                chartData={barData}
                configuration={{}}
            />,
        );

        const figure = screen.getByRole('figure', { name: PERF_CHART_LABELS[TEST_CHART_ID] });

        expect(figure).toHaveAttribute('aria-labelledby', screen.getByRole('heading', { level: 3 }).id);
        expect(figure).toHaveAccessibleDescription(PERF_CHART_SOURCES[TEST_CHART_ID]);
        expect(screen.queryByTestId(TEST_IDS.PERF_CHART_SUBTITLE)).toBeNull();
    });

    it('names its figure by its title and subtitle together, as a report name tells two charts apart', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                subtitle={<p>active-report</p>}
                chartData={barData}
                configuration={{}}
            />,
        );

        expect(
            screen.getByRole('figure', { name: `${PERF_CHART_LABELS[TEST_CHART_ID]} active-report` }),
        ).toHaveAccessibleDescription(PERF_CHART_SOURCES[TEST_CHART_ID]);
    });

    it('forwards className onto the chart frame', () => {
        const { container } = render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{}}
                className='flex-chart'
            />,
        );

        expect(container.querySelector('.chart-container.flex-chart')).toBeInTheDocument();
    });

    it('forwards a custom layout override without injecting Cartesian axes', () => {
        render(
            <PerfChart
                chartId={PerfChartId.OperationTypes}
                chartData={[{ type: 'pie', values: [1], labels: ['a'] } as Partial<PlotData>]}
                layout={PerfPieChartLayout}
            />,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout).toEqual(PerfPieChartLayout);
        expect(plotLayout).not.toBe(PerfPieChartLayout);
        expect(plotLayout?.margin).not.toBe(PerfPieChartLayout.margin);
        expect(plotLayout?.xaxis).toBeUndefined();
        expect(plotLayout?.yaxis).toBeUndefined();
    });

    it('does not apply legend-instructions when a custom layout is supplied', () => {
        const { container } = render(
            <PerfChart
                chartId={PerfChartId.OperationTypes}
                chartData={[{ type: 'pie', values: [1], labels: ['a'] } as Partial<PlotData>]}
                layout={PerfPieChartLayout}
                className='flex-chart'
            />,
        );

        expect(container.querySelector('.legend-instructions')).not.toBeInTheDocument();
        expect(container.querySelector('.chart-container.flex-chart')).toBeInTheDocument();
    });

    it('applies legend-instructions for Cartesian charts with showLegend', () => {
        const { container } = render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{ showLegend: true }}
            />,
        );

        expect(container.querySelector('.chart-container.legend-instructions')).toBeInTheDocument();
    });

    it('merges configuration into the Cartesian layout from getPerfChartLayout', () => {
        const nsAxis = getNsAxisConfig('Time (ns)', {
            range: [0, 1_000_000],
            tickvals: [0, 500_000, 1_000_000],
        });

        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{
                    margin: { l: 100, r: 0, b: 50, t: 0 },
                    xAxis: getNsAxisConfig('Operation', { tickformat: 'd' }),
                    yAxis: nsAxis,
                    yAxis2: { tickformat: NS_AXIS_TICK_FORMAT },
                }}
            />,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout?.paper_bgcolor).toBe('transparent');
        expect(plotLayout?.plot_bgcolor).toBe('transparent');
        expect(plotLayout?.margin).toEqual({ l: 100, r: 0, b: 50, t: 0 });
        expect(plotLayout?.xaxis?.fixedrange).toBe(true);
        expect(plotLayout?.xaxis?.title?.text).toBe('Operation');
        expect(plotLayout?.xaxis?.tickformat).toBe('d');
        expect(plotLayout?.yaxis?.fixedrange).toBe(true);
        expect(plotLayout?.yaxis2?.overlaying).toBe('y');
        expect(plotLayout?.yaxis?.title?.text).toBe('Time (ns)');
        expect(plotLayout?.yaxis?.tickformat).toBe(NS_AXIS_TICK_FORMAT);
        expect(plotLayout?.yaxis?.hoverformat).toBe(NS_AXIS_HOVER_FORMAT);
        expect(plotLayout?.yaxis?.range).toEqual([0, 1_000_000]);
        expect(plotLayout?.yaxis?.tickvals).toEqual([0, 500_000, 1_000_000]);
        expect(plotLayout?.yaxis2?.tickformat).toBe(NS_AXIS_TICK_FORMAT);
        expect(plotLayout?.yaxis?.title?.font).toEqual(baseLayout.yaxis?.title?.font);
        // Base title fields beyond font must survive merge (naive title replace would drop these).
        expect(plotLayout?.yaxis?.title?.standoff).toBe(baseLayout.yaxis?.title?.standoff);
        expect(plotLayout?.yaxis?.automargin).toBe(true);
        expect(plotLayout?.yaxis2?.title?.standoff).toBe(baseLayout.yaxis2?.title?.standoff);
        expect(plotLayout?.yaxis2?.automargin).toBe(true);
        expect(plotLayout?.yaxis2?.side).toBe('right');
    });

    it('lets a caller widen the axis title standoff without dropping the base title font', () => {
        const CALLER_STANDOFF = 34;

        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{
                    xAxis: { title: { text: 'Device time', standoff: CALLER_STANDOFF }, showticklabels: false },
                }}
            />,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout?.xaxis?.title?.text).toBe('Device time');
        expect(plotLayout?.xaxis?.title?.standoff).toBe(CALLER_STANDOFF);
        expect(plotLayout?.xaxis?.title?.font).toEqual(baseLayout.xaxis?.title?.font);
        expect(plotLayout?.xaxis?.showticklabels).toBe(false);
    });

    // The layout defaults used to be a module singleton that Plotly could mutate in place; the
    // factory is what now makes that impossible, so it is the thing worth pinning.
    it('builds independent layout defaults per call rather than sharing nested objects', () => {
        const first = getPerfChartLayout();
        const second = getPerfChartLayout();

        expect(first).toEqual(second);
        expect(first.margin).not.toBe(second.margin);
        expect(first.yaxis?.title?.font).not.toBe(second.yaxis?.title?.font);
    });

    // The memo is the whole reason the layout is derived rather than inlined: react-plotly.js
    // diffs layout by reference, so losing the identity redraws every chart per parent render.
    it('hands Plotly the same layout object across a re-render with unchanged configuration and data', () => {
        const { rerender } = render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={stableConfiguration}
            />,
        );

        rerender(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={stableConfiguration}
            />,
        );

        const [first, second] = getPlotInstances();
        expect(second).toBeDefined();
        expect(second.layout).toBe(first.layout);
    });

    // Plotly writes resolved axis ranges into the layout it is handed, so retaining one across a
    // data change would describe the previous dataset's extent.
    it('rebuilds the layout when the data changes even though configuration is unchanged', () => {
        const { rerender } = render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={stableConfiguration}
            />,
        );

        rerender(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={[{ type: 'bar', x: ['a'], y: [2] } as Partial<PlotData>]}
                configuration={stableConfiguration}
            />,
        );

        const [first, second] = getPlotInstances();
        expect(second.layout).not.toBe(first.layout);
        expect(second.layout).toEqual(first.layout);
    });

    it('applies an explicit all-zero margin rather than falling back to defaults', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{
                    margin: { l: 0, r: 0, b: 0, t: 0 },
                }}
            />,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout?.margin).toEqual({ l: 0, r: 0, b: 0, t: 0 });
        expect(plotLayout?.margin).not.toEqual(baseLayout.margin);
    });

    it('forwards annotations without sharing the caller-memoized objects', () => {
        const annotation = { x: '1 µs – 10 µs', text: '1 µs – 10 µs', font: { color: '#FFF' } };
        const annotations = [annotation];

        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{ annotations }}
            />,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout?.annotations).toEqual(annotations);
        expect(plotLayout?.annotations).not.toBe(annotations);
        expect(plotLayout?.annotations?.[0]).not.toBe(annotation);
        expect(plotLayout?.annotations?.[0]?.font).not.toBe(annotation.font);
    });

    it('omits annotations from the layout when configuration supplies none', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{}}
            />,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout?.annotations).toBeUndefined();
    });

    it('falls back to the shared layout margin when configuration omits margin', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={{}}
            />,
        );

        const plotLayout = getPlotInstances()[0]?.layout as Partial<Layout> | undefined;
        expect(plotLayout?.margin).toEqual(baseLayout.margin);
    });

    it('forwards onAnnotationClick to Plot', () => {
        const onAnnotationClick = vi.fn();

        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={stableConfiguration}
                onAnnotationClick={onAnnotationClick}
            />,
        );

        firePlotAnnotationClick(1);

        expect(onAnnotationClick).toHaveBeenCalledWith(expect.objectContaining({ index: 1 }));
    });

    it('renders keyboard controls after the plot and outside the figure', () => {
        render(
            <PerfChart
                chartId={TEST_CHART_ID}
                chartData={barData}
                configuration={stableConfiguration}
                controls={<button type='button'>Keyboard control</button>}
            />,
        );

        const control = screen.getByRole('button', { name: 'Keyboard control' });
        const figure = screen.getByRole('figure', { name: PERF_CHART_LABELS[TEST_CHART_ID] });

        expect(figure).not.toContainElement(control);
        expect(figure.nextElementSibling).toContainElement(control);
    });
});
