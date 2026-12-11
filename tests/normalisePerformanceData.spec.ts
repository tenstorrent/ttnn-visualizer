// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import alignByOpCode, { isMissingPerfRow } from '../src/functions/normalisePerformanceData';
import { OpType } from '../src/definitions/Performance';
import { TypedPerfTableRow } from '../src/model/PerfTable';

const row = (id: number, rawOpCode: string): TypedPerfTableRow =>
    ({
        id,
        op_type: OpType.DEVICE_OP,
        op_code: rawOpCode,
        raw_op_code: rawOpCode,
        overlap: null,
    }) as unknown as TypedPerfTableRow;

describe('alignByOpCode placeholders', () => {
    // A placeholder sits among the comparison rows the Overlap column is gated on, so any
    // figure above zero there would show the column on a report that never overlapped (#2240)
    it('gives a missing comparison op a null overlap', () => {
        // One op missing in four stays under the ratio at which a comparison is discarded
        const { data } = alignByOpCode(
            [row(1, 'Matmul'), row(2, 'Softmax'), row(3, 'Add'), row(4, 'Relu')],
            [[row(1, 'Matmul'), row(3, 'Add'), row(4, 'Relu')]],
        );
        const placeholders = data[1].filter(isMissingPerfRow);

        expect(placeholders).toHaveLength(1);
        expect(placeholders[0].overlap).toBeNull();
    });
});
