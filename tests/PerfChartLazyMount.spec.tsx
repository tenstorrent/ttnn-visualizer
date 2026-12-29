// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import type { PlotData } from 'plotly.js';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import { IntersectionObserverStub, stubIntersectionObserver } from './helpers/intersectionObserverStub';
import PerfChart from '../src/components/performance/PerfChart';
import { PERF_CHART_LABELS, PerfChartId } from '../src/definitions/PerformanceCharts';
import { PlotConfiguration } from '../src/definitions/PlotConfigurations';

const chartData = [{ type: 'bar', x: ['a'], y: [1] } as Partial<PlotData>];
const configuration: PlotConfiguration = {};

const chart = () => (
    <PerfChart
        chartId={PerfChartId.OpCountVsRuntime}
        id='lazy-chart'
        chartData={chartData}
        configuration={configuration}
    />
);

beforeEach(() => {
    stubIntersectionObserver();
});

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
    vi.unstubAllGlobals();
});

describe('PerfChart below the fold', () => {
    // A keyboard user tabbing down the page reaches a chart's controls before it scrolls near enough to plot
    it('renders its keyboard controls before the plot mounts', () => {
        render(
            <PerfChart
                chartId={PerfChartId.OpCountVsRuntime}
                id='lazy-chart'
                chartData={chartData}
                configuration={configuration}
                controls={<button type='button'>Keyboard control</button>}
            />,
        );

        expect(screen.queryByTestId('mock-plot')).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Keyboard control' })).toBeInTheDocument();
    });

    it('renders its frame but no plot until it nears the viewport', () => {
        const { container } = render(chart());

        expect(
            screen.getByRole('heading', { name: PERF_CHART_LABELS[PerfChartId.OpCountVsRuntime] }),
        ).toBeInTheDocument();
        expect(container.querySelector('#lazy-chart')).toBeInTheDocument();
        expect(
            screen.getByRole('figure', { name: PERF_CHART_LABELS[PerfChartId.OpCountVsRuntime] }),
        ).toBeInTheDocument();
        expect(container.querySelector('.perf-chart-plot-slot')).toBeInTheDocument();
        expect(screen.queryByTestId('mock-plot')).not.toBeInTheDocument();
        expect(getPlotInstances()).toHaveLength(0);
    });

    it('plots once it nears the viewport, and stays plotted across a re-render', () => {
        const { rerender } = render(chart());

        act(() => IntersectionObserverStub.instances[0].fire(true));

        expect(screen.getByTestId('mock-plot')).toBeInTheDocument();
        expect(getPlotInstances()).toHaveLength(1);
        expect(getPlotInstances()[0].data).toBe(chartData);

        rerender(chart());

        expect(screen.getAllByTestId('mock-plot')).toHaveLength(1);
        expect(IntersectionObserverStub.instances).toHaveLength(1);
    });
});
