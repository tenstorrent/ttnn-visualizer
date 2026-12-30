// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import multiChipDemo from '../src/assets/data/npe-demo-multi.json';
import singleChipDemo from '../src/assets/data/npe-demo-single.json';
import { convertLinkDemand } from '../src/functions/npeLinkDemand';
import { NPEData, NPE_LINK, UNKNOWN_LINK_DEMAND } from '../src/model/NPEModel';

// The files themselves, as `NPEDemoSelect.spec.tsx` puts a small trace in their place.
describe('the bundled NPE demos', () => {
    it.each([
        ['single chip', singleChipDemo],
        ['multichip', multiChipDemo],
    ])('give every link in the %s demo a percentage', (_, demo) => {
        const trace = convertLinkDemand(structuredClone(demo) as unknown as NPEData);
        const demands = trace.timestep_data.flatMap((timestep) =>
            timestep.link_demand.map((link) => link[NPE_LINK.DEMAND]),
        );

        expect(demands).not.toHaveLength(0);
        expect(demands).not.toContain(UNKNOWN_LINK_DEMAND);
    });
});
