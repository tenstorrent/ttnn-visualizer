// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import classNames from 'classnames';
import { ReactNode } from 'react';
import PerfChartHint from './PerfChartHint';
import {
    PERF_CHART_LABELS,
    PERF_CHART_SOURCES,
    PERF_CHART_TABLE_FILTER_HINT,
    PerfChartId,
} from '../../definitions/PerformanceCharts';
import { TEST_IDS } from '../../definitions/TestIds';
import 'styles/components/PerfChartFrame.scss';

const NO_HINTS: string[] = [];

export interface PerfChartFrameProps {
    /** Looks up the title and source line, so the two can't come from different charts. */
    chartId: PerfChartId;
    /** The frame's DOM id where it isn't `chartId`, as on each report's Operation Types chart. */
    id?: string;
    /** The title's id, for a plot to name it as its label. */
    titleId?: string;
    /** The subtitle's id, for a plot to name it after the title, as a report name tells two charts apart. */
    subtitleId?: string;
    /** The source line's id, for a plot to name it as its description. */
    sourceId?: string;
    className?: string;
    subtitle?: ReactNode;
    isClickable: boolean;
    /**
     * One line each below the title: guidance for in-plot controls the chart draws itself, e.g. the
     * duration bucket buttons, or a note on how the plotted data is summarised, e.g. bars that each
     * cover a run of operations. Plotly anchors annotation hover labels beside the annotation with no
     * way to place them above it, so per-control tooltips read poorly and the guidance lives here instead.
     */
    hints?: string[];
    children: ReactNode;
}

function PerfChartFrame({
    chartId,
    id = chartId,
    titleId,
    subtitleId,
    sourceId,
    className,
    subtitle,
    isClickable,
    hints = NO_HINTS,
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
            <h3 id={titleId}>{PERF_CHART_LABELS[chartId]}</h3>
            {subtitle != null && (
                <div
                    id={subtitleId}
                    className='perf-chart-subtitle'
                >
                    {subtitle}
                </div>
            )}
            <p
                id={sourceId}
                className='perf-chart-source'
                data-testid={TEST_IDS.PERF_CHART_SOURCE}
            >
                {PERF_CHART_SOURCES[chartId]}
            </p>
            {allHints.map((hint) => (
                <PerfChartHint
                    key={hint}
                    text={hint}
                />
            ))}
            {children}
        </div>
    );
}

export default PerfChartFrame;
