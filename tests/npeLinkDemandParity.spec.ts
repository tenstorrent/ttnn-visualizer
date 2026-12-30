// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { convertLinkDemand } from '../src/functions/npeLinkDemand';
import { NPEData, NPE_LINK, NoCID } from '../src/model/NPEModel';
import { namedCases } from './helpers/parityGolden';
import golden from './data/npeLinkDemandParity.json';

// The server's converter (#2826) wrote this golden, from test_npe_link_demand_parity.py; holding the
// browser's to it fails a change on either side. Regenerate with `pnpm run agent:parity-golden`.

interface ParityCase {
    name: string;
    trace: NPEData;
    converted: NPEData;
}

describe('convertLinkDemand', () => {
    it.each(namedCases(golden.cases as unknown as ParityCase[]))(
        'gives the rows the server gives: %s',
        (_, { trace, converted }) => {
            expect(convertLinkDemand(structuredClone(trace))).toEqual(converted);
        },
    );

    it.each([null, 'not a trace', 7, {}, { timestep_data: {} }])(
        'leaves what is not a trace for validation to refuse: %j',
        (notATrace) => {
            expect(convertLinkDemand(notATrace as unknown as NPEData)).toBe(notATrace);
        },
    );

    // A trace can name as many NoCs as it has rows.
    it("reads a row's link once, however many NoCs its timestep names", () => {
        let reads = 0;
        const row = Object.defineProperty([0, 1, 1, '', 45], NPE_LINK.NOC_ID, {
            get: () => {
                reads += 1;
                return NoCID.NOC0_EAST;
            },
        });
        const others = Array.from({ length: 99 }, (_, i) => [`NOC${i + 1}`, { max_link_demand: 100 }]);
        const noc = Object.fromEntries([...others, ['NOC0', { max_link_demand: 100 }]]);

        convertLinkDemand({ timestep_data: [{ link_demand: [row], noc }] } as unknown as NPEData);

        expect(row[NPE_LINK.DEMAND]).toBe(100);
        expect(reads).toBe(1);
    });
});
