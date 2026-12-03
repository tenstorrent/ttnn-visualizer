// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getDistinctValues, getPerfChipFilterValidValues, pruneToValidValues } from '../src/functions/perfChipFilters';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { BufferType } from '../src/model/BufferType';
import { OpType } from '../src/definitions/Performance';
import { MathFidelity } from '../src/definitions/MathFidelity';

const row = (fields: Partial<TypedPerfTableRow>): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        raw_op_code: 'Matmul',
        math_fidelity: '',
        buffer_type: null,
        layout: null,
        op_category: null,
        ...fields,
    }) as TypedPerfTableRow;

describe('getDistinctValues', () => {
    it('skips null, undefined and empty strings', () => {
        const rows = [
            row({ math_fidelity: '' }),
            row({ math_fidelity: MathFidelity.LoFi }),
            row({ math_fidelity: undefined as unknown as string }),
            row({ math_fidelity: MathFidelity.LoFi }),
        ];

        expect([...getDistinctValues(rows, 'math_fidelity')]).toEqual([MathFidelity.LoFi]);
        expect(getDistinctValues(rows, 'buffer_type').size).toBe(0);
    });

    it('keeps a zero value, since BufferType.DRAM is 0', () => {
        expect([...getDistinctValues([row({ buffer_type: BufferType.DRAM })], 'buffer_type')]).toEqual([
            BufferType.DRAM,
        ]);
    });
});

describe('pruneToValidValues', () => {
    it('returns the same array when every selection is still valid', () => {
        const current = ['a', 'b'];

        expect(pruneToValidValues(new Set(['a', 'b', 'c']), current)).toBe(current);
    });

    it('drops selections that are no longer valid, and null', () => {
        expect(pruneToValidValues(new Set(['a']), ['a', 'b', null])).toEqual(['a']);
    });
});

describe('getPerfChipFilterValidValues', () => {
    it('takes raw op codes from the option rows and the other filters from every row', () => {
        const combinedRows = [
            row({ raw_op_code: 'Matmul', math_fidelity: MathFidelity.HiFi4, buffer_type: BufferType.L1 }),
            row({ op_type: OpType.SIGNPOST, raw_op_code: 'signpost' }),
        ];
        // The option rows leave signposts out, so a signpost's code cannot count as valid.
        const rawOpCodeOptions = [combinedRows[0]];

        const validValues = getPerfChipFilterValidValues(combinedRows, rawOpCodeOptions);

        expect([...validValues.raw_op_code]).toEqual(['Matmul']);
        expect([...validValues.math_fidelity]).toEqual([MathFidelity.HiFi4]);
        expect([...validValues.buffer_type]).toEqual([BufferType.L1]);
        expect(validValues.layout.size).toBe(0);
        expect(validValues.op_category.size).toBe(0);
    });
});
