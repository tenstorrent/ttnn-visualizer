// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getActiveTransfersInTraceOrder, getTransferLookup } from '../src/functions/transferLookup';
import { NoCTransfer } from '../src/model/NPEModel';

const transfer = (id: number, totalBytes = 64) => ({ id, total_bytes: totalBytes }) as NoCTransfer;

describe('getTransferLookup', () => {
    it('finds each transfer by id, the first of a repeated id winning as a scan would', () => {
        const first = transfer(7, 1);
        const repeat = transfer(7, 2);
        const { transferById, transferIndexById } = getTransferLookup([transfer(3), first, repeat]);

        expect(transferById.get(7)).toBe(first);
        expect(transferIndexById.get(7)).toBe(1);
        expect(transferById.get(99)).toBeUndefined();
    });
});

describe('getActiveTransfersInTraceOrder with a repeated id', () => {
    const transfers = [transfer(7, 1), transfer(3), transfer(7, 2), transfer(5), transfer(7, 3)];
    const lookup = getTransferLookup(transfers);

    it('keeps every transfer of the id, as a filter of the whole list does', () => {
        const activeIds = [5, 7];

        expect(getActiveTransfersInTraceOrder(transfers, lookup, activeIds)).toEqual(
            transfers.filter((tr) => activeIds.includes(tr.id)),
        );
    });

    it('still finds the first transfer of the id by id', () => {
        expect(lookup.transferById.get(7)).toBe(transfers[0]);
        expect(lookup.repeatIndicesById.get(7)).toEqual([2, 4]);
        expect(lookup.repeatIndicesById.has(3)).toBe(false);
    });
});

describe('getActiveTransfersInTraceOrder', () => {
    const transfers = [transfer(10), transfer(20), transfer(30), transfer(40)];
    const lookup = getTransferLookup(transfers);

    it("returns a step's transfers in the trace's order, not the step's", () => {
        expect(getActiveTransfersInTraceOrder(transfers, lookup, [40, 10, 30]).map((tr) => tr.id)).toEqual([
            10, 30, 40,
        ]);
    });

    it('returns each transfer once and skips ids the trace lacks', () => {
        expect(getActiveTransfersInTraceOrder(transfers, lookup, [20, 99, 20]).map((tr) => tr.id)).toEqual([20]);
    });

    it('matches a filter of the whole list', () => {
        const activeIds = [30, 20];

        expect(getActiveTransfersInTraceOrder(transfers, lookup, activeIds)).toEqual(
            transfers.filter((tr) => activeIds.includes(tr.id)),
        );
    });
});
