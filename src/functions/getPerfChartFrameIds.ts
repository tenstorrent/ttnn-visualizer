// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import type { ReactNode } from 'react';

/** Whether a chart's subtitle draws anything: React draws nothing for null, undefined, a boolean, '' or an array of only those. */
export const hasPerfChartSubtitle = (subtitle: ReactNode): boolean =>
    Array.isArray(subtitle)
        ? subtitle.some(hasPerfChartSubtitle)
        : subtitle != null && typeof subtitle !== 'boolean' && subtitle !== '';

/** The ids a chart frame gives its title, subtitle and source line, and the label a plot takes from them. */
export interface PerfChartFrameIds {
    titleId: string;
    /** Undefined rather than null where no subtitle draws, as it goes straight into React's `id` prop, which takes no null. */
    subtitleId: string | undefined;
    sourceId: string;
    labelledBy: string;
}

/** Derives a chart frame's ids from one prefix, with a subtitle id only where a subtitle draws. */
export const getPerfChartFrameIds = (idPrefix: string, subtitle: ReactNode): PerfChartFrameIds => {
    const titleId = `${idPrefix}-title`;
    // A subtitle names the plot after the title, as a report name tells two charts apart.
    const subtitleId = hasPerfChartSubtitle(subtitle) ? `${idPrefix}-subtitle` : undefined;

    return {
        titleId,
        subtitleId,
        sourceId: `${idPrefix}-source`,
        labelledBy: subtitleId === undefined ? titleId : `${titleId} ${subtitleId}`,
    };
};
