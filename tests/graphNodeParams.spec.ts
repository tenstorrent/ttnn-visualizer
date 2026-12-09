// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getGraphNodeAddress, isGloballyAllocatedCircularBuffer } from '../src/functions/graphNodeParams';

describe('getGraphNodeAddress', () => {
    it.each([
        ['a numeric string', '99488', 99488],
        ['a number', 99488, 99488],
        ['zero', '0', 0],
    ])('reads %s', (_case, address, expected) => {
        expect(getGraphNodeAddress({ address })).toBe(expected);
    });

    it.each([
        ['null', null],
        ['missing', undefined],
        ['not a number', 'x'],
    ])('is null when the address is %s', (_case, address) => {
        expect(getGraphNodeAddress({ address })).toBeNull();
    });

    it('is null without params', () => {
        expect(getGraphNodeAddress(null)).toBeNull();
    });
});

describe('isGloballyAllocatedCircularBuffer', () => {
    it.each([
        ['1', true],
        [1, true],
        ['0', false],
        [undefined, false],
    ])('reads globally_allocated %s as %s', (flag, expected) => {
        expect(isGloballyAllocatedCircularBuffer({ globally_allocated: flag })).toBe(expected);
    });
});
