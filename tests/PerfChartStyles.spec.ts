// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getCompiledRules, getCompiledStylesheet } from './helpers/compiledStylesheets';

describe('PerfChart styles', () => {
    it('grows a chart frame with the lines above its plot, so they never push it into the next chart', () => {
        const frameRules = getCompiledRules(getCompiledStylesheet('src/scss/components/PerfChart.scss')).filter(
            (rule) => rule.selectors.includes('.chart-container'),
        );

        expect(frameRules).toHaveLength(1);
        expect(frameRules[0].body).toMatch(/min-height:\s*500px/);
        expect(frameRules[0].body).not.toMatch(/(^|[;\s])height:/);
    });
});
