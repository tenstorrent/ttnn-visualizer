// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Classes } from '@blueprintjs/core';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import NPEView from '../src/components/npe/NPEViewComponent';
import { CommonInfo, LinkUtilization, NPEData, NoCID, UNKNOWN_LINK_DEMAND } from '../src/model/NPEModel';
import { TestProviders } from './helpers/TestProviders';
import { focusTooltipTarget } from './helpers/focusTooltipTarget';

vi.mock('../src/functions/recordEvent', () => ({ default: vi.fn() }));

// Spelled out, not imported: the view builds its text from the same constants, so importing them would hide a mix-up.
const SIMULATION = "tt-npe's simulation";
const TRACED_BYTES = "traced bytes against tt-npe's modelled DRAM peak";
const GRID_NOTE = /^Link colors show demand in tt-npe's simulation/;
const DETAILS_NOTE = /^Percentages are link demand in tt-npe's simulation/;

const COMMON_INFO: CommonInfo = {
    version: '1.0.0',
    arch: 'wormhole_b0',
    congestion_model_name: 'fast',
    cycles_per_timestep: 32,
    device_name: 'wormhole_b0',
    dram_bw_util: 41.5,
    link_demand: 12.25,
    link_util: 10.75,
    max_link_demand: 55.5,
    mcast_write_link_util: 1.25,
    num_cols: 10,
    num_rows: 12,
};

// The figures tt-npe works out from a trace, each with words only its own explanation uses and the source it names.
const FIGURES = [
    { label: 'NoC Link Demand', value: '12.25%', meaning: 'transfers asked for', source: SIMULATION },
    { label: 'NoC Link Utilization', value: '10.75%', meaning: 'links carried', source: SIMULATION },
    { label: 'Max NoC Link Demand', value: '55.50%', meaning: 'highest average over all links', source: SIMULATION },
    { label: 'Multicast Write Link Utilization', value: '1.25%', meaning: 'only multicast writes', source: SIMULATION },
    { label: 'DRAM Bandwidth Utilization', value: '41.50%', meaning: 'DRAM read and write', source: TRACED_BYTES },
];

// Words that pass a figure off as a hardware reading, or a raw tt-npe key such as `link_demand`.
const MISLEADING_WORDS = /measured|observed|[a-z]_[a-z]/i;

// One transfer on each NoC, both through the chip's first core, with demands at the two ends of the color scale, and
// one through the next core whose link's demand is unknown.
const LINKS: LinkUtilization[] = [
    [0, 0, 0, NoCID.NOC0_EAST, 0.1, undefined],
    [0, 0, 0, NoCID.NOC1_WEST, 200, undefined],
    [0, 0, 1, NoCID.NOC0_EAST, UNKNOWN_LINK_DEMAND, undefined],
];

const makeNpeData = (): NPEData =>
    ({
        common_info: COMMON_INFO,
        chips: { 0: [0, 0, 0, 0] },
        noc_transfers: LINKS.map((link, id) => ({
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
                active_transfers: LINKS.map((_, id) => id),
                // Copied because Transfers Scope Mode writes each link's scope into its row.
                link_demand: LINKS.map((link) => [...link]),
            },
        ],
    }) as unknown as NPEData;

const renderView = () =>
    render(
        <TestProviders>
            <NPEView npeData={makeNpeData()} />
        </TestProviders>,
    );

const getRunSummaryLabel = (label: string) => screen.getByText(`${label}:`);

// Only the grid strokes a canvas, once per link each time it paints, so the last strokes are what it shows.
const recordLinkColors = () => {
    const strokes: string[] = [];

    vi.spyOn(CanvasRenderingContext2D.prototype, 'stroke').mockImplementation(function recordStroke(
        this: CanvasRenderingContext2D,
    ) {
        strokes.push(String(this.strokeStyle));
    });

    return () => strokes.slice(-LINKS.length);
};

const selectFirstCore = () => {
    const grid = document.querySelector('.congestion-canvas') as HTMLCanvasElement;
    // jsdom lays nothing out, and a grid with no size finds no link under a click.
    vi.spyOn(grid, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 1, 1));
    fireEvent.click(grid, { clientX: 0, clientY: 0 });
};

afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    window.localStorage.clear();
});

describe('NPEView Run summary', () => {
    it.each(FIGURES)(
        'shows $label as $value, and says what it is and where it comes from',
        ({ label, value, meaning, source }) => {
            renderView();

            expect(getRunSummaryLabel(label).closest('div')).toHaveTextContent(`${label}: ${value}`);
            expect(getRunSummaryLabel(label)).toHaveAccessibleDescription(expect.stringContaining(meaning));
            expect(getRunSummaryLabel(label)).toHaveAccessibleDescription(expect.stringContaining(source));
        },
    );

    it("never calls a figure measured or DRAM's simulated, or names a raw tt-npe key", () => {
        renderView();

        FIGURES.forEach(({ label }) =>
            expect(getRunSummaryLabel(label)).not.toHaveAccessibleDescription(expect.stringMatching(MISLEADING_WORDS)),
        );
        expect(getRunSummaryLabel('DRAM Bandwidth Utilization')).not.toHaveAccessibleDescription(
            expect.stringMatching(/simulat/i),
        );
    });

    it("opens a label's tooltip from the keyboard, with the text a screen reader gets", async () => {
        renderView();
        const label = getRunSummaryLabel('Max NoC Link Demand');
        const getTooltip = () => document.querySelector(`.${Classes.TOOLTIP}`);

        focusTooltipTarget(label);

        await waitFor(() => expect(getTooltip()).toBeInTheDocument());
        expect(label).toHaveAccessibleDescription(getTooltip()?.textContent ?? '');
    });
});

describe('NPEView chip grid', () => {
    it('says its link colors show simulated demand, naming the low, high and unknown colors it draws in both palettes', () => {
        const getLinkColors = recordLinkColors();
        renderView();

        expect(screen.getByText(GRID_NOTE)).toHaveTextContent(/green \(low\).*red \(high\).*grey is unknown/);
        expect(getLinkColors()).toEqual(['#00ff00', '#ff0000', '#646464']);

        fireEvent.click(screen.getByLabelText('Alternate congestion colors'));

        expect(screen.getByText(GRID_NOTE)).toHaveTextContent(/blue \(low\).*orange \(high\).*grey is unknown/);
        expect(getLinkColors()).toEqual(['#0064ff', '#ffa500', '#646464']);
    });

    it('drops that note in Transfers Scope Mode, where the colors show scope instead', () => {
        const getLinkColors = recordLinkColors();
        renderView();

        fireEvent.click(screen.getByRole('button', { name: 'Transfers Scope Mode' }));

        expect(screen.queryByText(GRID_NOTE)).not.toBeInTheDocument();
        // The transfers have the same scope, so their links share a color however far apart their demands are.
        expect(new Set(getLinkColors()).size).toBe(1);

        fireEvent.click(screen.getByRole('button', { name: 'Congestion Mode' }));

        expect(screen.getByText(GRID_NOTE)).toBeInTheDocument();
    });
});

describe('NPEView active-transfer details', () => {
    it("says once that every NoC's percentage is simulated link demand", () => {
        renderView();
        const details = within(screen.getByRole('complementary'));

        expect(details.queryByText(DETAILS_NOTE)).not.toBeInTheDocument();

        selectFirstCore();

        expect(details.getByText(/NOC0_EAST\s*0\.1%/)).toBeInTheDocument();
        expect(details.getByText(/NOC1_WEST\s*200%/)).toBeInTheDocument();
        expect(details.getAllByText(DETAILS_NOTE)).toHaveLength(1);
        expect(details.getByText(DETAILS_NOTE)).toHaveTextContent(
            /ports \(_IN, _OUT\) are given in percent of a link's bandwidth too.*full below 100%/,
        );
    });
});
