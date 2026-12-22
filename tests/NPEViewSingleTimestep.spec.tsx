// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Blueprint's slider divides by max - min, so on a trace of one timestep the timeline scrubber
 * would place its handle and label at NaN%. The view shows a label in its place instead.
 */

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import NPEView from '../src/components/npe/NPEViewComponent';
import { NPEData } from '../src/model/NPEModel';

// The heavy visual children, data hooks and usage events are irrelevant to the scrubber
vi.mock('../src/functions/recordEvent', () => ({ default: vi.fn() }));
vi.mock('../src/components/npe/NPETimelineComponent', () => ({ default: () => null }));
vi.mock('../src/components/npe/TensixTransferRenderer', () => ({ default: () => null }));
vi.mock('../src/components/npe/RouteOriginsRenderer', () => ({ RouteOriginsRenderer: () => null }));
vi.mock('../src/components/npe/ActiveTransferDetails', () => ({ default: () => null }));
vi.mock('../src/components/npe/NPEMetadata', () => ({ default: () => null }));
vi.mock('../src/components/npe/EmptyChipRenderer', () => ({ EmptyChipRenderer: () => null }));
vi.mock('../src/components/npe/NPEZoneFilterComponent', () => ({ default: () => null }));
vi.mock('../src/components/GlobalSwitch', () => ({ default: () => null }));
vi.mock('../src/functions/createToastNotification', async () => {
    const { toastNotificationModuleMock } = await import('./helpers/mockToastNotification');

    return toastNotificationModuleMock();
});
vi.mock('../src/components/npe/useNPEHandlers', () => ({
    useSelectedTransferGrouping: () => ({ transferListSelectionRendering: new Map(), groupedTransfersByNoCID: {} }),
    useShowActiveTransfers: () => vi.fn(),
}));
vi.mock('../src/hooks/useAPI', () => ({
    useNodeType: () => ({
        architecture: { arch_name: 'wormhole_b0', grid: { x_size: 2, y_size: 2 } },
        cores: [],
        dram: [],
        eth: [],
        pcie: [],
    }),
}));

const makeNpeData = (timestepCount: number): NPEData =>
    ({
        common_info: { arch: 'wormhole_b0', version: '1.0.0', cycles_per_timestep: 10 },
        chips: { '0': [0, 0, 0, 0] },
        noc_transfers: [],
        timestep_data: Array.from({ length: timestepCount }, (_, index) => ({
            start_cycle: index * 10,
            end_cycle: index * 10 + 9,
            active_transfers: [],
            link_demand: [],
        })),
        zones: [],
    }) as unknown as NPEData;

afterEach(() => {
    cleanup();
    vi.clearAllMocks();
});

describe('NPEView timeline scrubber', () => {
    it('shows a label in place of the scrubber on a trace of one timestep', () => {
        render(<NPEView npeData={makeNpeData(1)} />);

        expect(screen.getByText('Timestep 0')).toBeInTheDocument();
        expect(screen.queryByRole('slider', { name: 'Timeline scrubber' })).not.toBeInTheDocument();
    });

    it('labels the one timestep by cycle on the cycles scale', () => {
        render(<NPEView npeData={makeNpeData(1)} />);

        fireEvent.click(screen.getByRole('button', { name: 'Cycles' }));

        expect(screen.getByText('Cycle 0')).toBeInTheDocument();
        expect(screen.queryByText('Timestep 0')).not.toBeInTheDocument();
    });

    it('draws the scrubber on a trace of two timesteps', () => {
        render(<NPEView npeData={makeNpeData(2)} />);

        expect(screen.getByRole('slider', { name: 'Timeline scrubber' })).toHaveAttribute('aria-valuemax', '1');
        expect(screen.queryByText('Timestep 0')).not.toBeInTheDocument();
    });
});
