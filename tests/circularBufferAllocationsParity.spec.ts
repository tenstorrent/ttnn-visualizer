// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getCircularBufferAllocations } from '../src/functions/allocationSizes';
import { Node } from '../src/model/APIData';
import { indexedCases } from './helpers/parityGolden';
import golden from './data/circularBufferAllocationsParity.json';

// `GET /api/circular-buffer-allocations` counts these from each operation's graph on the server
// (#2460), so the Allocation sizes tab need not download every graph.
// test_circular_buffer_allocations_parity.py wrote this golden from the server's port; holding
// the app's function to it fails a change on either side. Regenerate with
// `pnpm run agent:parity-golden`.

interface GraphCase {
    graph: unknown[];
    allocations: [number, number][];
}

describe('circular buffer allocations', () => {
    it.each(indexedCases(golden.graphs as GraphCase[]))(
        'graph %i: the counted circular buffers match the server',
        (_, { graph, allocations: expected }) => {
            const allocations = getCircularBufferAllocations([{ id: 1, device_operations: graph as Node[] }]);

            expect(allocations.map(({ address, size }) => [address, size])).toEqual(expected);
        },
    );
});
