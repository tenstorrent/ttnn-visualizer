// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { type ComponentProps, useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import NPEDemoSelect, { NPEDemoData } from '../src/components/npe/NPEDemoSelect';
import { NPEData, NoCID } from '../src/model/NPEModel';
import { TestProviders } from './helpers/TestProviders';

// A Wormhole link asked for all it can carry, in the bytes per cycle a trace file gives.
const { fullLinkTrace } = vi.hoisted(() => ({
    fullLinkTrace: {
        common_info: { version: '1.0.0', arch: 'wormhole_b0' },
        noc_transfers: [],
        timestep_data: [{ active_transfers: [], link_demand: [[0, 1, 1, 'NOC0_EAST', 30]] }],
    },
}));

vi.mock('../src/assets/data/npe-demo-single.json', () => ({ default: fullLinkTrace }));
vi.mock('../src/assets/data/npe-demo-multi.json', () => ({ default: fullLinkTrace }));

afterEach(cleanup);

const SINGLE_CHIP = 'NPE single chip demo';
const MULTI_CHIP = 'NPE multichip demo';

// Keeps the demo picked, as the NPE route does.
const DemoSelect = ({
    setDemoData,
    onDemoSelected,
}: Pick<ComponentProps<typeof NPEDemoSelect>, 'setDemoData' | 'onDemoSelected'>) => {
    const [selectedDemo, setSelectedDemo] = useState<NPEDemoData | null>(null);

    return (
        <NPEDemoSelect
            selectedDemo={selectedDemo}
            setSelectedDemo={setSelectedDemo}
            setDemoData={setDemoData}
            onDemoSelected={onDemoSelected}
        />
    );
};

const renderDemoSelect = () => {
    const setDemoData = vi.fn<(data: NPEData | null) => void>();
    const onDemoSelected = vi.fn();
    render(
        <TestProviders>
            <DemoSelect
                setDemoData={setDemoData}
                onDemoSelected={onDemoSelected}
            />
        </TestProviders>,
    );
    return { setDemoData, onDemoSelected };
};

const pick = async (label: string) => {
    fireEvent.click(screen.getByRole('button'));
    fireEvent.click(within(await screen.findByRole('option', { name: label })).getByText(label));
};

describe('NPEDemoSelect', () => {
    it('gives link demand as a percentage however often a demo is picked (#2826)', async () => {
        const { setDemoData } = renderDemoSelect();

        await pick(MULTI_CHIP);
        await pick(SINGLE_CHIP);
        await pick(MULTI_CHIP);

        const fullLink = [[0, 1, 1, NoCID.NOC0_EAST, 100]];
        expect(setDemoData.mock.calls.map(([data]) => data?.timestep_data[0].link_demand)).toEqual([
            fullLink,
            fullLink,
            fullLink,
        ]);
    });

    it('leaves the open demo as it is when it is picked again, as new data would reset the view', async () => {
        const { setDemoData, onDemoSelected } = renderDemoSelect();

        await pick(MULTI_CHIP);
        await pick(MULTI_CHIP);

        expect(setDemoData).toHaveBeenCalledTimes(1);
        // Each pick still begins a load attempt in the route.
        expect(onDemoSelected).toHaveBeenCalledTimes(2);
    });
});
