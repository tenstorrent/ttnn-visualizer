// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import BufferSummary from '../src/routes/BufferSummary';
import { TAB_IDS } from '../src/definitions/BufferSummary';
import { selectedBufferSummaryTabAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';

vi.mock('../src/components/buffer-summary/BufferSummaryTab', () => ({ default: () => <p>buffer panel</p> }));
vi.mock('../src/components/buffer-summary/L1PeakComposition', () => ({ default: () => <p>peak panel</p> }));
vi.mock('../src/components/buffer-summary/AllocationSizes', () => ({ default: () => <p>allocation sizes panel</p> }));
vi.mock('../src/hooks/useAPI', () => ({ useGetClusterDescription: () => ({ data: undefined }) }));

const mount = (tab: TAB_IDS) =>
    render(
        <TestProviders initialAtomValues={[[selectedBufferSummaryTabAtom, tab]]}>
            <BufferSummary />
        </TestProviders>,
    );

describe('BufferSummary tabs', () => {
    afterEach(cleanup);

    it('opens the allocation sizes panel from its tab, without the plot and table jump buttons', () => {
        mount(TAB_IDS.L1);

        expect(screen.getByRole('button', { name: /Table view/ })).toBeInTheDocument();

        fireEvent.click(screen.getByRole('tab', { name: /Allocation sizes/ }));

        expect(screen.getByText('allocation sizes panel')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Table view/ })).not.toBeInTheDocument();
    });

    it.each([TAB_IDS.L1, TAB_IDS.DRAM])('keeps the jump buttons on the %s tab', (tab) => {
        mount(tab);

        expect(screen.getByRole('button', { name: /Plot view/ })).toBeInTheDocument();
    });

    it('leaves them off the peak composition tab', () => {
        mount(TAB_IDS.PEAK);

        expect(screen.queryByRole('button', { name: /Plot view/ })).not.toBeInTheDocument();
    });
});
