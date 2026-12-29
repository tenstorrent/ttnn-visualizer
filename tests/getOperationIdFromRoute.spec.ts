// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import getOperationIdFromRoute from '../src/functions/getOperationIdFromRoute';

// `parseInt` read a numeric prefix and `Number` accepts signs, exponents, hex and padding, so each
// of these would otherwise name a real operation or `NaN`.
const MALFORMED_SEGMENTS = [
    '',
    'abc',
    'latest',
    '5abc',
    '1.5',
    '-3',
    '+3',
    '1e5',
    '0x10',
    '  7',
    '7 ',
    'NaN',
    '99999999999999999999',
];

describe('getOperationIdFromRoute', () => {
    it.each([
        ['0', 0],
        ['5', 5],
        ['007', 7],
        [String(Number.MAX_SAFE_INTEGER), Number.MAX_SAFE_INTEGER],
    ])('reads %s as operation %d', (segment, expected) => {
        expect(getOperationIdFromRoute(segment)).toBe(expected);
    });

    it('names no operation when the route has no segment', () => {
        expect(getOperationIdFromRoute(undefined)).toBeNull();
    });

    it.each(MALFORMED_SEGMENTS)('names no operation for the malformed segment %j', (segment) => {
        expect(getOperationIdFromRoute(segment)).toBeNull();
    });
});
