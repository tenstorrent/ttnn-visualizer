// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import NPEView from '../src/components/npe/NPEViewComponent';
import { DeviceArchitecture } from '../src/definitions/DeviceArchitecture';
import { LinkUtilization, NPEData, NPE_COORDINATES, NoCID, UNKNOWN_LINK_DEMAND } from '../src/model/NPEModel';
import { TestProviders } from './helpers/TestProviders';

const COLUMNS = 10;
const ROWS = 12;

// One core with a link on each NoC, its neighbours in the next column and row, and the same core of another chip.
const LINKS: LinkUtilization[] = [
    [0, 0, 0, NoCID.NOC0_EAST, 40, undefined],
    [0, 0, 0, NoCID.NOC1_WEST, 90, undefined],
    [0, 0, 1, NoCID.NOC0_EAST, 60, undefined],
    [0, 1, 0, NoCID.NOC0_EAST, 120, undefined],
    [1, 0, 0, NoCID.NOC0_EAST, 175, undefined],
];
const UNKNOWN_LINK: LinkUtilization = [0, 0, 0, NoCID.NOC0_EAST, UNKNOWN_LINK_DEMAND, undefined];

// One timestep, with a transfer over each link.
const makeNpeData = (links: LinkUtilization[]): NPEData =>
    ({
        common_info: {
            version: '1.0.0',
            arch: DeviceArchitecture.WORMHOLE,
            cycles_per_timestep: 32,
            num_cols: COLUMNS,
            num_rows: ROWS,
        },
        chips: { 0: [0, 0, 0, 0], 1: [1, 0, 0, 0] },
        noc_transfers: links.map((link, id) => ({
            id,
            src: [0, 0, 0],
            dst: [[0, 0, 1]],
            total_bytes: 2048,
            noc_event_type: '',
            route: [{ injection_rate: 28, links: [link] }],
        })),
        timestep_data: [
            {
                start_cycle: 0,
                end_cycle: 31,
                active_transfers: links.map((_, id) => id),
                link_demand: links,
            },
        ],
    }) as unknown as NPEData;

const renderView = (links: LinkUtilization[]) =>
    render(
        <TestProviders>
            <NPEView npeData={makeNpeData(links)} />
        </TestProviders>,
    );

// jsdom lays nothing out, and the view works out what is under the pointer from an element's size.
const giveSize = (element: Element, width: number, height: number) =>
    vi.spyOn(element, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, width, height));

const selectCore = ([chip, y, x]: NPE_COORDINATES) => {
    const grid = document.querySelectorAll('.congestion-canvas')[chip];
    giveSize(grid, COLUMNS * 10, ROWS * 10);
    fireEvent.click(grid, { clientX: x * 10 + 5, clientY: y * 10 + 5 });
};

const hoverTimeline = () => {
    const timeline = document.querySelector('.npe-timeline-canvas-stack') as HTMLElement;
    giveSize(timeline, 10, 10);
    fireEvent.mouseMove(timeline, { clientX: 5, clientY: 5 });
};

const getDetails = () => within(screen.getByRole('complementary'));

afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
});

describe('NPEView link demand', () => {
    it.each(LINKS)('gives core %i-%i-%i its own %s demand (#2827)', (chip, y, x, nocId, demand) => {
        renderView(LINKS);

        selectCore([chip, y, x]);

        expect(getDetails().getByText(`Active transfers through ${chip}-${y}-${x}`)).toBeInTheDocument();
        expect(getDetails().getByText(new RegExp(`${nocId}\\s*${demand}%`))).toBeInTheDocument();
    });

    it('shows a link of unknown bandwidth as N/A and in grey, never as a percentage (#2826)', () => {
        renderView([UNKNOWN_LINK]);

        selectCore([0, 0, 0]);

        const link = getDetails().getByText(/NOC0_EAST\s*N\/A/);
        expect(link.querySelector('.color-square')).toHaveStyle({ backgroundColor: 'rgb(100, 100, 100)' });
        expect(getDetails().queryByText(/%/)).not.toBeInTheDocument();
    });

    it("shows N/A as Max Demand in the timeline's hover card where the bandwidth is unknown (#2826)", () => {
        renderView([UNKNOWN_LINK]);

        hoverTimeline();

        expect(screen.getByText(/^Max Demand.*: N\/A$/)).toBeInTheDocument();
    });
});
