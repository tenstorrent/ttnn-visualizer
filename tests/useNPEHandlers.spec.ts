// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { isLinkOnGrid, useSelectedTransferGrouping } from '../src/components/npe/useNPEHandlers';
import { NoCID, NoCLink, NoCRoute, NoCTransfer } from '../src/model/NPEModel';

const ROWS = 12;
const COLS = 10;

// A trace is parsed JSON, so a coordinate can be anything JSON can hold.
const asLink = (deviceId: unknown, row: unknown, col: unknown, nocId: unknown = NoCID.NOC0_EAST): NoCLink =>
    [deviceId, row, col, nocId] as unknown as NoCLink;

const transferWith = (id: number, links: NoCLink[]): NoCTransfer =>
    ({ id, route: [{ links } as unknown as NoCRoute] }) as unknown as NoCTransfer;

const group = (links: NoCLink[], selectedNode: { coords: number[] } | null = null) =>
    renderHook(() => useSelectedTransferGrouping([transferWith(7, links)], selectedNode, ROWS, COLS)).result.current;

describe('isLinkOnGrid', () => {
    it.each([
        [0, 0],
        [ROWS - 1, COLS - 1],
    ])('accepts row %s, column %s', (row, col) => {
        expect(isLinkOnGrid(asLink(0, row, col), ROWS, COLS)).toBe(true);
    });

    it.each([
        ['__proto__', 0],
        [0, '__proto__'],
        ['constructor', 0],
        ['1', 1],
        [-1, 0],
        [0, -1],
        [1.5, 0],
        [ROWS, 0],
        [0, COLS],
        [1e9, 0],
        [Number.NaN, 0],
        [null, 0],
        [undefined, 0],
    ])('refuses row %s, column %s', (row, col) => {
        expect(isLinkOnGrid(asLink(0, row, col), ROWS, COLS)).toBe(false);
    });
});

describe('useSelectedTransferGrouping', () => {
    const arrayPrototype = Array.prototype as unknown as Record<string, unknown>;

    afterEach(() => {
        // Whatever a failing run wrote, so it cannot fail the tests after it.
        for (const key of Object.keys(arrayPrototype)) {
            delete arrayPrototype[key];
        }
    });

    it('groups the links of a chip by row and column', () => {
        const { transferListSelectionRendering } = group([asLink(2, 3, 4), asLink(2, 3, 4, NoCID.NOC1_WEST)]);

        expect(transferListSelectionRendering.get(2)?.[3][4]).toEqual([
            { transfer: 7, nocId: NoCID.NOC0_EAST },
            { transfer: 7, nocId: NoCID.NOC1_WEST },
        ]);
    });

    it.each([
        ['a row', asLink(0, '__proto__', 5)],
        ['a column', asLink(0, 0, '__proto__')],
    ])('does not write to Array.prototype through %s named __proto__', (_name, link) => {
        const { transferListSelectionRendering } = group([link]);

        expect(Object.keys(arrayPrototype)).toEqual([]);
        expect(([] as unknown[])[5]).toBeUndefined();
        expect(transferListSelectionRendering.size).toBe(0);
    });

    it('skips a link beyond the chip and keeps the ones on it', () => {
        const { transferListSelectionRendering } = group([asLink(0, 1e9, 0), asLink(0, 1, 2)]);

        const rows = transferListSelectionRendering.get(0);
        expect(rows).toHaveLength(2);
        expect(rows?.[1][2]).toEqual([{ transfer: 7, nocId: NoCID.NOC0_EAST }]);
    });

    it.each(['constructor', '__proto__', 'toString'])('groups a NoC id of %s as its own key', (nocId) => {
        const { groupedTransfersByNoCID } = group([asLink(0, 1, 2, nocId)], { coords: [0, 1, 2] });

        expect(Object.keys(groupedTransfersByNoCID)).toEqual([nocId]);
        expect(Object.entries(groupedTransfersByNoCID)[0][1].map(({ id }) => id)).toEqual([7]);
    });
});
