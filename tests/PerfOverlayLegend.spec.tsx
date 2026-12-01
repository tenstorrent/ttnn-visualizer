// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';

import PerfOverlayLegend from '../src/components/perf-overlay/PerfOverlayLegend';
import { NO_PERF_BAR_LABEL } from '../src/definitions/PerfOverlayStatus';
import { formatDuration } from '../src/functions/formatting';

afterEach(cleanup);

const renderLegend = () => {
    render(
        <PerfOverlayLegend
            minNs={10_000}
            maxNs={50_000}
        />,
    );
    return screen.getByLabelText('Perf overlay legend');
};

describe('PerfOverlayLegend', () => {
    it('keys the ramp by its bounds', () => {
        const legend = renderLegend();

        expect(legend).toHaveTextContent(formatDuration(10_000));
        expect(legend).toHaveTextContent(formatDuration(50_000));
    });

    it('says what a node without a bar means', () => {
        // A missing bar is the only mark an unmapped op gets, so the key has to name it.
        expect(renderLegend()).toHaveTextContent(NO_PERF_BAR_LABEL);
    });
});
