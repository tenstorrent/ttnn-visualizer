// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';

import PerfOverlayLegend from '../src/components/perf-overlay/PerfOverlayLegend';
import { NO_PERF_DATA_LABEL } from '../src/definitions/PerfOverlayStatus';
import { formatDuration } from '../src/functions/formatting';

afterEach(cleanup);

describe('PerfOverlayLegend', () => {
    it('keys the ramp by its bounds', () => {
        render(
            <PerfOverlayLegend
                minNs={10_000}
                maxNs={50_000}
            />,
        );

        const legend = screen.getByLabelText('Perf overlay legend');
        expect(legend).toHaveTextContent(formatDuration(10_000));
        expect(legend).toHaveTextContent(formatDuration(50_000));
    });

    it('says what a node without a bar means', () => {
        // A missing bar is the only mark an unmapped op gets, so the key has to name it.
        render(
            <PerfOverlayLegend
                minNs={10_000}
                maxNs={50_000}
            />,
        );

        expect(screen.getByLabelText('Perf overlay legend')).toHaveTextContent(`No bar: ${NO_PERF_DATA_LABEL}`);
    });
});
