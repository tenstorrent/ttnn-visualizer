// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { type ReactNode, createElement } from 'react';
import { describe, expect, it } from 'vitest';
import { getPerfChartFrameIds, hasPerfChartSubtitle } from '../src/functions/getPerfChartFrameIds';

// Named for the test titles, where an element or '' would print poorly.
const SUBTITLES: { name: string; subtitle: ReactNode; draws: boolean }[] = [
    { name: 'a report name', subtitle: 'report-a', draws: true },
    { name: 'an element', subtitle: createElement('p', null, 'report-a'), draws: true },
    { name: '0, which React draws', subtitle: 0, draws: true },
    { name: 'an array with a report name', subtitle: [null, 'report-a'], draws: true },
    { name: 'undefined', subtitle: undefined, draws: false },
    { name: 'null', subtitle: null, draws: false },
    { name: 'an empty string', subtitle: '', draws: false },
    { name: 'false', subtitle: false, draws: false },
    { name: 'true', subtitle: true, draws: false },
    { name: 'an empty array', subtitle: [], draws: false },
    { name: 'an array of only null and false', subtitle: [null, false], draws: false },
];

describe('hasPerfChartSubtitle', () => {
    it.each(SUBTITLES)('says whether $name draws', ({ subtitle, draws }) => {
        expect(hasPerfChartSubtitle(subtitle)).toBe(draws);
    });
});

describe('getPerfChartFrameIds', () => {
    it.each(SUBTITLES)(
        'labels a plot by its title, then any subtitle that draws, given $name',
        ({ subtitle, draws }) => {
            expect(getPerfChartFrameIds('chart', subtitle)).toEqual({
                titleId: 'chart-title',
                subtitleId: draws ? 'chart-subtitle' : undefined,
                sourceId: 'chart-source',
                labelledBy: draws ? 'chart-title chart-subtitle' : 'chart-title',
            });
        },
    );
});
