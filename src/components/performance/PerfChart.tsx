// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import type { Annotations, ClickAnnotationEvent, Layout, LayoutAxis, PlotData, PlotMouseEvent } from 'plotly.js';
import classNames from 'classnames';
import { ReactNode, useId, useMemo, useRef } from 'react';
import Plot from '../../libs/PlotComponent';
import {
    AxisConfig,
    PerfChartConfig,
    PlotConfiguration,
    getPerfChartLayout,
} from '../../definitions/PlotConfigurations';
import PerfChartFrame, { type PerfChartFrameProps } from './PerfChartFrame';
import { type PerfChartHintItem } from './PerfChartHint';
import { useNearViewport } from '../../hooks/useNearViewport';
import { getPerfChartFrameIds } from '../../functions/getPerfChartFrameIds';
import 'styles/components/PerfChart.scss';

/** How far outside the viewport a chart starts plotting, so it has plotted by the time it scrolls in. */
const PLOT_MOUNT_MARGIN_PX = 600;

interface PerfChartSharedProps extends Pick<PerfChartFrameProps, 'chartId' | 'id' | 'subtitle' | 'className'> {
    chartData: Partial<PlotData>[];
    onPlotClick?: (event: Readonly<PlotMouseEvent>) => void;
    /** Fires for annotations declared with `captureevents`, e.g. in-plot filter controls. */
    onAnnotationClick?: (event: Readonly<ClickAnnotationEvent>) => void;
    /** Lines below the click hint: guidance for in-plot controls, or how the plotted data is summarised. */
    hints?: PerfChartHintItem[];
    /** Keyboard-operable equivalents of the in-plot click targets; see PerfChartFrame. */
    controls?: ReactNode;
}

/** Custom layout (e.g. pie) — mutually exclusive with configuration. */
type PerfChartCustomLayoutProps = PerfChartSharedProps & {
    layout: Partial<Layout>;
    configuration?: never;
};

/** Cartesian charts — mutually exclusive with custom `layout` (e.g. pie). */
type PerfChartCartesianProps = PerfChartSharedProps & {
    configuration: PlotConfiguration;
    layout?: never;
};

type PerfChartProps = PerfChartCustomLayoutProps | PerfChartCartesianProps;

function mergeAxis(base: Partial<LayoutAxis> | undefined, axis?: AxisConfig): Partial<LayoutAxis> {
    return {
        ...base,
        ...axis,
        // Caller-supplied title fields win, but the base title font survives a title override.
        title: {
            ...base?.title,
            ...axis?.title,
        },
    };
}

/** Callers memoize their annotations, and Plotly writes computed fields into the ones it is handed. */
function cloneAnnotations(annotations: Partial<Annotations>[]): Partial<Annotations>[] {
    return annotations.map((annotation) => ({
        ...annotation,
        ...(annotation.font ? { font: { ...annotation.font } } : {}),
    }));
}

function cloneCustomLayout(layout: Partial<Layout>): Partial<Layout> {
    return {
        ...layout,
        ...(layout.margin ? { margin: { ...layout.margin } } : {}),
    };
}

function getCartesianLayout(configuration: PlotConfiguration): Partial<Layout> {
    const baseLayout = getPerfChartLayout();

    return {
        ...baseLayout,
        showlegend: configuration.showLegend || false,
        margin: { ...(configuration.margin ?? baseLayout.margin!) },
        ...(configuration.annotations ? { annotations: cloneAnnotations(configuration.annotations) } : {}),
        legend: {
            orientation: 'h',
            font: {
                family: 'sans-serif',
            },
            bgcolor: '#dee2e6', // tt-grey-7
            bordercolor: '#fff', // tt-white
            borderwidth: 2,
            x: 0.5,
            y: -0.25,
            xanchor: 'center',
        },
        barmode: configuration.barMode,
        xaxis: mergeAxis(baseLayout.xaxis, configuration.xAxis),
        yaxis: mergeAxis(baseLayout.yaxis, configuration.yAxis),
        yaxis2: mergeAxis(baseLayout.yaxis2, configuration.yAxis2),
    };
}

function PerfChart(props: PerfChartProps) {
    const { chartData, chartId, id, subtitle, className, onPlotClick, onAnnotationClick, hints, controls } = props;
    const isClickable = onPlotClick != null;
    const isCustomLayout = props.layout != null;
    const idPrefix = useId();
    const ids = getPerfChartFrameIds(idPrefix, subtitle);
    const plotSlotRef = useRef<HTMLDivElement>(null);
    const isNearViewport = useNearViewport(plotSlotRef, PLOT_MOUNT_MARGIN_PX);
    // react-plotly.js diffs layout by reference, so a fresh object here redraws every chart on
    // every render of the owning view. Callers must memoize their configuration to benefit.
    //
    // Derived with the data rather than beside it because Plotly writes computed fields into the
    // layout it is handed — resolved axis ranges above all. Retaining one across a data change
    // would hand back a layout already carrying the previous dataset's extent, so the pair is
    // rebuilt together and `data` is threaded through this memo to keep them in step.
    const { data, layout } = useMemo(
        () => ({
            data: chartData,
            layout:
                props.layout != null
                    ? // Clone custom layouts — pie charts share PerfPieChartLayout as a module singleton.
                      cloneCustomLayout(props.layout)
                    : getCartesianLayout(props.configuration),
        }),
        [chartData, props.layout, props.configuration],
    );
    // Legend CSS hint is Cartesian-only; custom layout owns its own legend chrome.
    const showLegendInstructions = !isCustomLayout && Boolean(props.configuration?.showLegend);

    return (
        <PerfChartFrame
            chartId={chartId}
            id={id}
            ids={ids}
            className={classNames('chart-container', className, {
                'legend-instructions': showLegendInstructions,
            })}
            subtitle={subtitle}
            isClickable={isClickable}
            hints={hints}
            controls={controls}
        >
            {/* Plotly drawing is the Charts tab's cost, so a chart plots only as it nears the viewport.
                The frame and this fixed-height slot stay, so jump links and the scroll spy still find it. */}
            <div
                ref={plotSlotRef}
                className='perf-chart-plot-slot'
                role='figure'
                aria-labelledby={ids.labelledBy}
                aria-describedby={ids.sourceId}
            >
                {isNearViewport && (
                    <Plot
                        className='chart'
                        data={data}
                        layout={layout}
                        config={PerfChartConfig}
                        onClick={onPlotClick}
                        onClickAnnotation={onAnnotationClick}
                        useResizeHandler
                    />
                )}
            </div>
        </PerfChartFrame>
    );
}

export default PerfChart;
