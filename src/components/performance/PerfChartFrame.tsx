// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import classNames from 'classnames';
import { ReactNode } from 'react';
import PerfChartHint, { PerfChartHintItem } from './PerfChartHint';
import {
    PERF_CHART_LABELS,
    PERF_CHART_SOURCES,
    PERF_CHART_TABLE_FILTER_HINT,
    PerfChartId,
} from '../../definitions/PerformanceCharts';
import { TEST_IDS } from '../../definitions/TestIds';
import { type PerfChartFrameIds, hasPerfChartSubtitle } from '../../functions/getPerfChartFrameIds';
import 'styles/components/PerfChartFrame.scss';

const NO_HINTS: string[] = [];

export interface PerfChartFrameProps {
    /** Looks up the title and source line, so the two can't come from different charts. */
    chartId: PerfChartId;
    /** The frame's DOM id where it isn't `chartId`, as on each report's Operation Types chart. */
    id?: string;
    /** The title, subtitle and source line ids from `getPerfChartFrameIds`, for a plot to name and describe itself by. */
    ids?: PerfChartFrameIds;
    className?: string;
    subtitle?: ReactNode;
    isClickable: boolean;
    /**
     * One line each below the title: guidance for in-plot controls the chart draws itself, e.g. the
     * duration bucket buttons, or a note on how the plotted data is summarised, e.g. bars that each
     * cover a run of operations. Plotly anchors annotation hover labels beside the annotation with no
     * way to place them above it, so per-control tooltips read poorly and the guidance lives here instead.
     */
    hints?: PerfChartHintItem[];
    /**
     * Keyboard-operable equivalents of the in-plot click targets. Rendered after the plot and outside
     * it, so they are reachable before a lazily mounted plot draws and the figure describes only itself.
     */
    controls?: ReactNode;
    children: ReactNode;
}

function PerfChartFrame({
    chartId,
    id = chartId,
    ids,
    className,
    subtitle,
    isClickable,
    hints = NO_HINTS,
    controls,
    children,
}: PerfChartFrameProps) {
    const allHints = isClickable ? [PERF_CHART_TABLE_FILTER_HINT, ...hints] : hints;

    return (
        <div
            id={id}
            className={classNames(className, {
                'perf-chart-clickable': isClickable,
            })}
        >
            <h3 id={ids?.titleId}>{PERF_CHART_LABELS[chartId]}</h3>
            {hasPerfChartSubtitle(subtitle) && (
                <div
                    id={ids?.subtitleId}
                    data-testid={TEST_IDS.PERF_CHART_SUBTITLE}
                >
                    {subtitle}
                </div>
            )}
            <p
                id={ids?.sourceId}
                className='perf-chart-source'
                data-testid={TEST_IDS.PERF_CHART_SOURCE}
            >
                {PERF_CHART_SOURCES[chartId]}
            </p>
            {allHints.map((hint) => {
                const { text, id: hintId } = typeof hint === 'string' ? { text: hint, id: undefined } : hint;

                return (
                    <PerfChartHint
                        key={text}
                        text={text}
                        id={hintId}
                    />
                );
            })}
            {children}
            {controls != null && <div className='perf-chart-controls'>{controls}</div>}
        </div>
    );
}

export default PerfChartFrame;
