// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';

import { sumDeviceTimeNs, summariseMemberDeviceTime } from '../src/components/operation-graph/opGraphMemberTime';

const deviceTimeNsOf = (operationId: number) =>
    new Map([
        [1, 30],
        [2, 20],
    ]).get(operationId);

describe('summariseMemberDeviceTime', () => {
    it('sums the operations with a device time and counts them', () => {
        expect(summariseMemberDeviceTime([1, 2, 3], deviceTimeNsOf)).toEqual({ totalNs: 50, linkedCount: 2 });
    });

    it('reports no linked operations when none has a device time', () => {
        expect(summariseMemberDeviceTime([3, 4], deviceTimeNsOf)).toEqual({ totalNs: 0, linkedCount: 0 });
    });

    it('gives the total sumDeviceTimeNs gives', () => {
        expect(sumDeviceTimeNs([1, 2, 3], deviceTimeNsOf)).toBe(50);
    });
});
