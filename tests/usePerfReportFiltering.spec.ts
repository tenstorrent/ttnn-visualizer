// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { renderHook } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import usePerfReportFiltering from '../src/components/performance/usePerfReportFiltering';
import { ColumnKeys, PerfTableFilters } from '../src/definitions/PerfTable';
import { OpType } from '../src/definitions/Performance';
import { OperationCategories } from '../src/definitions/StackedPerfTable';
import { DeviceOperationLayoutTypes } from '../src/model/APIData';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { PerfChipFilterSelections } from '../src/store/app';

// Cases PerfReport.spec.tsx does not cover: datasets of unequal length without normalisation, which
// two reports with different op counts reach once normalisation is switched off, and a column
// filter other than the op code search, which the UI cannot set today.

const NO_CHIP_FILTERS: PerfChipFilterSelections = {
    raw_op_code: [],
    math_fidelity: [],
    buffer_type: [],
    layout: [],
    op_category: [],
};
const CCL_ONLY: PerfChipFilterSelections = { ...NO_CHIP_FILTERS, op_category: [OperationCategories.CCL] };
const TILE_LAYOUT_FILTER: PerfTableFilters = { [ColumnKeys.Layout]: DeviceOperationLayoutTypes.TILE };

const row = (
    id: number,
    opCode: string,
    opCategory: OperationCategories,
    layout: DeviceOperationLayoutTypes | null = null,
): TypedPerfTableRow =>
    ({
        id,
        op_type: OpType.DEVICE_OP,
        op_code: opCode,
        raw_op_code: opCode,
        op_category: opCategory,
        layout,
        math_fidelity: '',
        buffer_type: null,
        device_time: 5,
        advice: [],
    }) as unknown as TypedPerfTableRow;

interface FilterOptions {
    data: TypedPerfTableRow[];
    comparisonData: TypedPerfTableRow[][];
    isNormalisationApplied: boolean;
    chipFilterSelections?: PerfChipFilterSelections;
    filters?: PerfTableFilters;
}

const runFiltering = ({
    data,
    comparisonData,
    isNormalisationApplied,
    chipFilterSelections = NO_CHIP_FILTERS,
    filters = {},
}: FilterOptions) => {
    const { result } = renderHook(() =>
        usePerfReportFiltering({
            data,
            comparisonData,
            isNormalisationApplied,
            filters,
            chipFilterSelections,
            activeDurationBucketFilterList: [],
            filterBySignpost: [],
        }),
    );

    return {
        primary: result.current.filteredRows.map((filteredRow) => filteredRow.id),
        comparisons: result.current.filteredComparisonRowsList.map((dataset) =>
            dataset.map((filteredRow) => filteredRow.id),
        ),
    };
};

describe('usePerfReportFiltering', () => {
    it('keeps a comparison match past the end of a shorter primary report, without normalisation', () => {
        const { primary, comparisons } = runFiltering({
            data: [row(1, 'Matmul', OperationCategories.COMPUTE)],
            comparisonData: [
                [row(11, 'Matmul', OperationCategories.COMPUTE), row(12, 'AllGather', OperationCategories.CCL)],
            ],
            isNormalisationApplied: false,
            chipFilterSelections: CCL_ONLY,
        });

        expect(primary).toEqual([]);
        expect(comparisons).toEqual([[12]]);
    });

    it('does not keep an index whose only match a column filter removes, without normalisation', () => {
        // Index 0: only the comparison row is CCL, and the layout filter removes it.
        // Index 1: the comparison row is CCL and passes the layout filter, so both rows stay.
        // Index 2: the primary row keeps the index, but the layout filter still drops the comparison row.
        const { primary, comparisons } = runFiltering({
            data: [
                row(1, 'Matmul', OperationCategories.COMPUTE, DeviceOperationLayoutTypes.TILE),
                row(2, 'Add', OperationCategories.COMPUTE, DeviceOperationLayoutTypes.TILE),
                row(3, 'Mul', OperationCategories.CCL, DeviceOperationLayoutTypes.TILE),
            ],
            comparisonData: [
                [
                    row(11, 'Matmul', OperationCategories.CCL, DeviceOperationLayoutTypes.ROW_MAJOR),
                    row(12, 'Add', OperationCategories.CCL, DeviceOperationLayoutTypes.TILE),
                    row(13, 'Mul', OperationCategories.COMPUTE, DeviceOperationLayoutTypes.ROW_MAJOR),
                ],
            ],
            isNormalisationApplied: false,
            chipFilterSelections: CCL_ONLY,
            filters: TILE_LAYOUT_FILTER,
        });

        expect(primary).toEqual([2, 3]);
        expect(comparisons).toEqual([[12]]);
    });

    it('applies a column filter to the primary report only, with normalisation', () => {
        // Aligned rows share an index, so only the primary row is checked against column filters: the
        // ROW_MAJOR comparison row at index 0 still keeps that index, and the ROW_MAJOR primary row at
        // index 2 drops it although its comparison row is a TILE CCL match.
        const { primary, comparisons } = runFiltering({
            data: [
                row(1, 'Matmul', OperationCategories.COMPUTE, DeviceOperationLayoutTypes.TILE),
                row(2, 'Add', OperationCategories.COMPUTE, DeviceOperationLayoutTypes.TILE),
                row(3, 'Mul', OperationCategories.COMPUTE, DeviceOperationLayoutTypes.ROW_MAJOR),
            ],
            comparisonData: [
                [
                    row(11, 'Matmul', OperationCategories.CCL, DeviceOperationLayoutTypes.ROW_MAJOR),
                    row(12, 'Add', OperationCategories.CCL, DeviceOperationLayoutTypes.TILE),
                    row(13, 'Mul', OperationCategories.CCL, DeviceOperationLayoutTypes.TILE),
                ],
            ],
            isNormalisationApplied: true,
            chipFilterSelections: CCL_ONLY,
            filters: TILE_LAYOUT_FILTER,
        });

        expect(primary).toEqual([1, 2]);
        expect(comparisons).toEqual([[11, 12]]);
    });

    it.each([true, false])('keeps every row when no filter is active (normalised: %s)', (isNormalisationApplied) => {
        const { primary, comparisons } = runFiltering({
            data: [row(1, 'Matmul', OperationCategories.COMPUTE), row(2, 'Add', OperationCategories.COMPUTE)],
            comparisonData: [[row(11, 'Matmul', OperationCategories.CCL), row(12, 'Add', OperationCategories.CCL)]],
            isNormalisationApplied,
        });

        expect(primary).toEqual([1, 2]);
        expect(comparisons).toEqual([[11, 12]]);
    });
});
