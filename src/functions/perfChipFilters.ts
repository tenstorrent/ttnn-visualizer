// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import type { PerfChipFilterValidValues } from '../store/app';
import { TypedPerfTableRow } from '../model/PerfTable';

/**
 * Drops selections the current data can no longer offer, preserving the array identity when
 * nothing changed so the effect that calls this cannot loop.
 */
export const pruneToValidValues = <T>(validValues: ReadonlySet<NonNullable<T>>, currentFilters: T[]): T[] => {
    const nextFilters = currentFilters.filter((value) => value != null && validValues.has(value));

    return nextFilters.length === currentFilters.length ? currentFilters : nextFilters;
};

/**
 * The distinct values of one row field that its chip filter can offer. Skips empty strings as well
 * as null, as MultiSelectField does, so a value it never lists cannot count as valid.
 */
export const getDistinctValues = <K extends keyof TypedPerfTableRow>(
    rows: TypedPerfTableRow[],
    key: K,
): Set<NonNullable<TypedPerfTableRow[K]>> => {
    const values = new Set<NonNullable<TypedPerfTableRow[K]>>();

    for (const row of rows) {
        const value = row[key];

        if (value !== null && value !== undefined && value !== '') {
            values.add(value);
        }
    }

    return values;
};

/**
 * The values each chip filter can offer. Raw op codes come from the option rows, which leave out
 * signposts; every other filter offers what any dataset's rows hold.
 */
export const getPerfChipFilterValidValues = (
    combinedRows: TypedPerfTableRow[],
    rawOpCodeOptions: TypedPerfTableRow[],
): PerfChipFilterValidValues => ({
    raw_op_code: getDistinctValues(rawOpCodeOptions, 'raw_op_code'),
    math_fidelity: getDistinctValues(combinedRows, 'math_fidelity'),
    buffer_type: getDistinctValues(combinedRows, 'buffer_type'),
    layout: getDistinctValues(combinedRows, 'layout'),
    op_category: getDistinctValues(combinedRows, 'op_category'),
});
