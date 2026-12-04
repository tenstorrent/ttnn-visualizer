// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { groupPerfRowsByOpCode } from '../src/functions/groupPerfRowsByOpCode';
import { TypedPerfTableRow } from '../src/model/PerfTable';

const row = (rawOpCode: string | null | undefined, deviceTime: number | null = null): TypedPerfTableRow =>
    ({ raw_op_code: rawOpCode, device_time: deviceTime }) as unknown as TypedPerfTableRow;

describe('groupPerfRowsByOpCode', () => {
    it('counts rows and sums device time per op code', () => {
        const { byOpCode } = groupPerfRowsByOpCode([row('Matmul', 10), row('Conv2d', 5), row('Matmul', 30)]);

        expect(byOpCode.get('Matmul')).toEqual({ count: 2, deviceTime: 40 });
        expect(byOpCode.get('Conv2d')).toEqual({ count: 1, deviceTime: 5 });
    });

    it('keys op codes in order of first appearance', () => {
        const { byOpCode } = groupPerfRowsByOpCode([row('Softmax'), row('Matmul'), row('Softmax'), row('Conv2d')]);

        expect([...byOpCode.keys()]).toEqual(['Softmax', 'Matmul', 'Conv2d']);
    });

    it('leaves out rows with no op code but counts their device time in the total', () => {
        const { byOpCode, totalDeviceTime } = groupPerfRowsByOpCode([
            row('Matmul', 10),
            row(null, 1),
            row(undefined, 2),
            row('', 4),
        ]);

        expect([...byOpCode.keys()]).toEqual(['Matmul']);
        expect(totalDeviceTime).toBe(17);
    });

    it('treats a missing device time as zero', () => {
        const { byOpCode, totalDeviceTime } = groupPerfRowsByOpCode([row('Matmul', null), row('Matmul', 6)]);

        expect(byOpCode.get('Matmul')).toEqual({ count: 2, deviceTime: 6 });
        expect(totalDeviceTime).toBe(6);
    });

    it('returns an empty map and a zero total for no rows', () => {
        const { byOpCode, totalDeviceTime } = groupPerfRowsByOpCode([]);

        expect(byOpCode.size).toBe(0);
        expect(totalDeviceTime).toBe(0);
    });
});
