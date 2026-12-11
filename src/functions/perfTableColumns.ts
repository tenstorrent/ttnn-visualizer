// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import {
    ColumnDefinition,
    ColumnKeys,
    Columns,
    HardwareCounterColumns,
    L1PressureColumns,
    LOCKED_PERF_COLUMN_KEYS,
} from '../definitions/PerfTable';

const OP_ID_INSERTION_POINT = 1;
const L1_PRESSURE_INSERTION_POINT = 2;
const HIGH_DISPATCH_INSERTION_POINT = Columns.findIndex((column) => column.key === ColumnKeys.BufferType);
const HARDWARE_COUNTER_INSERTION_POINT = Columns.findIndex((column) => column.key === ColumnKeys.Hash);

export interface EligiblePerfColumnsFlags {
    hasOpIds: boolean;
    hasL1PressureData: boolean;
    hiliteHighDispatch: boolean;
    hasNpe: boolean;
    hasSubDeviceIds: boolean;
    hasMultipleAvailableCoreBudgets: boolean;
    hasOverlap: boolean;
    // Empty until the user opts in to the hardware counter columns.
    hardwareCounterKeys: ReadonlySet<ColumnKeys>;
}

export function getEligiblePerfColumns(flags: EligiblePerfColumnsFlags): ColumnDefinition[] {
    // The columns only a partitioned capture fills, offered when tt-perf-report's own table shows
    // them (`show_sub_device_ids` and `show_available_cores` in perf_report.py). Checked once over
    // the assembled list, so where a column sits in `Columns` cannot take it out of the check.
    const isEligible = (column: ColumnDefinition) =>
        (column.key !== ColumnKeys.SUB_DEVICE || flags.hasSubDeviceIds) &&
        (column.key !== ColumnKeys.AVAILABLE_CORES || flags.hasSubDeviceIds || flags.hasMultipleAvailableCoreBudgets) &&
        // Overlap is only measured on partitioned captures, so it stays off every other report (#2240).
        (column.key !== ColumnKeys.OVERLAP || flags.hasOverlap);

    return [
        ...Columns.slice(0, OP_ID_INSERTION_POINT),
        ...(flags.hasOpIds ? [{ name: 'OP', key: ColumnKeys.OP, sortable: true }] : []),
        ...Columns.slice(OP_ID_INSERTION_POINT, L1_PRESSURE_INSERTION_POINT),
        ...(flags.hasL1PressureData ? L1PressureColumns : []),
        ...Columns.slice(L1_PRESSURE_INSERTION_POINT, HIGH_DISPATCH_INSERTION_POINT),
        ...(flags.hiliteHighDispatch ? [{ name: 'Slow', key: ColumnKeys.HighDispatch }] : []),
        ...Columns.slice(HIGH_DISPATCH_INSERTION_POINT, HARDWARE_COUNTER_INSERTION_POINT),
        ...HardwareCounterColumns.filter((column) => flags.hardwareCounterKeys.has(column.key)),
        ...Columns.slice(HARDWARE_COUNTER_INSERTION_POINT),
        ...(flags.hasNpe ? [{ name: 'NPE', key: ColumnKeys.GlobalCallCount }] : []),
    ].filter(isEligible);
}

export function getVisiblePerfColumns(
    eligibleColumns: ColumnDefinition[],
    hiddenColumnKeys: ColumnKeys[],
): ColumnDefinition[] {
    const hiddenKeys = new Set(hiddenColumnKeys);

    return eligibleColumns.filter(
        (column) => LOCKED_PERF_COLUMN_KEYS.includes(column.key) || !hiddenKeys.has(column.key),
    );
}

export function getFooterColumns(visibleColumns: ColumnDefinition[]): ColumnDefinition[] {
    const opCodeIndex = visibleColumns.findIndex((column) => column.key === ColumnKeys.OpCode);

    return visibleColumns
        .filter((column) => column.footerSpan !== 0)
        .map((column) => {
            if (column.key === ColumnKeys.OpCode && opCodeIndex >= 0) {
                const trailingSkippedCount = visibleColumns
                    .slice(opCodeIndex + 1)
                    .filter((trailingColumn) => trailingColumn.footerSpan === 0).length;

                return { ...column, footerSpan: 1 + trailingSkippedCount };
            }

            return column;
        });
}
