// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { FIGURE_SOURCE_LABELS, FigureSource } from '../src/definitions/FigureSources';

describe('FIGURE_SOURCE_LABELS', () => {
    // Pinned literally: other views and the docs name sources in these same words.
    it('names each source in the shared terms', () => {
        expect(Object.values(FigureSource)).toEqual([
            'device_profiler',
            'op_metadata',
            'performance_model',
            'npe_simulation',
            'traced_bytes',
        ]);
        expect(FIGURE_SOURCE_LABELS).toEqual({
            [FigureSource.DEVICE_PROFILER]: 'device-profiler timing',
            [FigureSource.OP_METADATA]: 'op metadata',
            [FigureSource.PERFORMANCE_MODEL]: "tt-metal's performance model",
            [FigureSource.NPE_SIMULATION]: "tt-npe's simulation",
            [FigureSource.TRACED_BYTES]: 'traced bytes',
        });
    });
});
