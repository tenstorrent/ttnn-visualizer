// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { NO_PERF_DATA_LABEL } from '../../definitions/PerfOverlayStatus';
import { formatDuration } from '../../functions/formatting';
import { PERF_GRADIENT_CSS } from '../../functions/perfOverlay';
import 'styles/components/PerfOverlay.scss';

interface PerfOverlayLegendProps {
    minNs: number;
    maxNs: number;
}

const PerfOverlayLegend = ({ minNs, maxNs }: PerfOverlayLegendProps) => (
    <div
        className='perf-overlay-legend'
        aria-label='Perf overlay legend'
    >
        <div className='perf-overlay-legend-title'>Kernel duration (log)</div>
        <div
            className='perf-overlay-legend-gradient'
            style={{ background: PERF_GRADIENT_CSS }}
            aria-hidden='true'
        />
        <div className='perf-overlay-legend-bounds'>
            <span>{formatDuration(minNs)}</span>
            <span>{formatDuration(maxNs)}</span>
        </div>
        <div className='perf-overlay-legend-unmapped'>
            <span
                className='perf-overlay-legend-unmapped-swatch'
                aria-hidden='true'
            />
            <span className='perf-overlay-legend-unmapped-label'>No bar: {NO_PERF_DATA_LABEL}</span>
        </div>
    </div>
);

export default PerfOverlayLegend;
