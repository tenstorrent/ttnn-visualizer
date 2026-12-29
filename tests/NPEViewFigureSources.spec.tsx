// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Classes } from '@blueprintjs/core';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import NPEView from '../src/components/npe/NPEViewComponent';
import { calculateLinkCongestionColor } from '../src/components/npe/drawingApi';
import { NPE_SIMULATION, TRACED_BYTES } from '../src/definitions/FigureSources';
import { ALTERNATE_LINK_COLORS_NOTE, LINK_COLORS_NOTE, TRANSFER_PERCENTAGES_NOTE } from '../src/definitions/NPEData';
import { CommonInfo, LinkUtilization, NPEData, NoCID } from '../src/model/NPEModel';
import { TestProviders } from './helpers/TestProviders';
import { focusTooltipTarget } from './helpers/focusTooltipTarget';

vi.mock('../src/functions/recordEvent', () => ({ default: vi.fn() }));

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

// The figures tt-npe works out from a trace, as the Run summary shows them, each with the source it has to name.
const FIGURES = [
    { label: 'NoC Link Demand', value: '12.25%', source: NPE_SIMULATION },
    { label: 'NoC Link Utilization', value: '10.75%', source: NPE_SIMULATION },
    { label: 'Max NoC Link Demand', value: '55.50%', source: NPE_SIMULATION },
    { label: 'Multicast Write Link Utilization', value: '1.25%', source: NPE_SIMULATION },
    { label: 'DRAM Bandwidth Utilization', value: '41.50%', source: TRACED_BYTES },
];

// Words that pass a figure off as a hardware reading, or a raw tt-npe key such as `link_demand`.
const MISLEADING_WORDS = /measured|observed|[a-z]_[a-z]/i;

// One transfer on each NoC, both through the chip's first core.
const LINKS: LinkUtilization[] = [
    [0, 0, 0, NoCID.NOC0_EAST, 50, undefined],
    [0, 0, 0, NoCID.NOC1_WEST, 75, undefined],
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

const selectFirstCore = () => {
    const grid = document.querySelector('.congestion-canvas') as HTMLCanvasElement;
    // jsdom lays nothing out, and the grid ignores clicks while it has no size.
    vi.spyOn(grid, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 1, 1));
    fireEvent.click(grid, { clientX: 0, clientY: 0 });
};

afterEach(() => {
    cleanup();
    window.localStorage.clear();
});

describe('NPEView Run summary', () => {
    it.each(FIGURES)('shows $label as $value and says where it comes from', ({ label, value, source }) => {
        renderView();

        expect(getRunSummaryLabel(label).closest('div')).toHaveTextContent(`${label}: ${value}`);
        expect(getRunSummaryLabel(label)).toHaveAccessibleDescription(expect.stringContaining(source));
    });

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
    it('says its link colors show simulated demand, naming the colors in use', () => {
        renderView();

        expect(screen.getByText(LINK_COLORS_NOTE)).toHaveTextContent(NPE_SIMULATION);
        expect(screen.queryByText(ALTERNATE_LINK_COLORS_NOTE)).not.toBeInTheDocument();

        fireEvent.click(screen.getByLabelText('Alternate congestion colors'));

        expect(screen.getByText(ALTERNATE_LINK_COLORS_NOTE)).toHaveTextContent(NPE_SIMULATION);
        expect(screen.queryByText(LINK_COLORS_NOTE)).not.toBeInTheDocument();
    });

    it('drops that note in Transfers Scope Mode, where the colors show scope instead', () => {
        renderView();

        fireEvent.click(screen.getByRole('button', { name: 'Transfers Scope Mode' }));

        expect(screen.queryByText(LINK_COLORS_NOTE)).not.toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Congestion Mode' }));

        expect(screen.getByText(LINK_COLORS_NOTE)).toBeInTheDocument();
    });

    // The notes spell the colors out, so a change to what the links are drawn in has to reach them.
    it.each([
        {
            note: LINK_COLORS_NOTE,
            words: /green.*red/,
            isAlternate: false,
            drawn: ['rgb(0, 255, 0)', 'rgb(255, 0, 0)'],
        },
        {
            note: ALTERNATE_LINK_COLORS_NOTE,
            words: /blue.*orange/,
            isAlternate: true,
            drawn: ['rgb(0, 100, 255)', 'rgb(255, 165, 0)'],
        },
    ])('names the colors its links are drawn in, low to high: $words', ({ note, words, isAlternate, drawn }) => {
        // The second demand is past the top of the scale, where the color stops changing.
        const lowAndHigh = [0, 1_000].map((demand) => calculateLinkCongestionColor(demand, 0, isAlternate));

        expect(note).toMatch(words);
        expect(lowAndHigh).toEqual(drawn);
    });
});

describe('NPEView active-transfer details', () => {
    it("says once that every NoC's percentage is simulated link demand", () => {
        renderView();
        const details = within(screen.getByRole('complementary'));

        expect(details.queryByText(TRANSFER_PERCENTAGES_NOTE)).not.toBeInTheDocument();

        selectFirstCore();

        expect(details.getByText(/NOC0_EAST\s*50%/)).toBeInTheDocument();
        expect(details.getByText(/NOC1_WEST\s*75%/)).toBeInTheDocument();
        expect(details.getAllByText(TRANSFER_PERCENTAGES_NOTE)).toHaveLength(1);
        expect(details.getByText(TRANSFER_PERCENTAGES_NOTE)).toHaveTextContent(NPE_SIMULATION);
    });
});
