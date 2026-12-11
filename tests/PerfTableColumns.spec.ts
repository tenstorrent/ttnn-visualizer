// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { describe, expect, it } from 'vitest';
import { ColumnKeys, Columns } from '../src/definitions/PerfTable';
import {
    EligiblePerfColumnsFlags,
    getEligiblePerfColumns,
    getFooterColumns,
    getVisiblePerfColumns,
} from '../src/functions/perfTableColumns';

// Every flag off, so a case names only the flags it is about.
const buildFlags = (overrides: Partial<EligiblePerfColumnsFlags> = {}): EligiblePerfColumnsFlags => ({
    hasOpIds: false,
    hasL1PressureData: false,
    hiliteHighDispatch: false,
    hasNpe: false,
    hasSubDeviceIds: false,
    hasMultipleAvailableCoreBudgets: false,
    hasOverlap: false,
    hardwareCounterKeys: new Set(),
    ...overrides,
});

describe('PerfTable column helpers', () => {
    it('builds eligible columns from feature flags', () => {
        const eligibleColumns = getEligiblePerfColumns(
            buildFlags({
                hasOpIds: true,
                hasL1PressureData: true,
                hiliteHighDispatch: true,
                hasNpe: true,
                hasSubDeviceIds: true,
                hasMultipleAvailableCoreBudgets: true,
                hasOverlap: true,
            }),
        );

        expect(eligibleColumns.map((column) => column.key)).toEqual([
            ColumnKeys.Id,
            ColumnKeys.OP,
            ColumnKeys.TotalPercent,
            ColumnKeys.L1Fullness,
            ColumnKeys.Bound,
            ColumnKeys.OpCode,
            ColumnKeys.OpCategory,
            ColumnKeys.Flags,
            ColumnKeys.Device,
            ColumnKeys.SUB_DEVICE,
            ColumnKeys.HighDispatch,
            ColumnKeys.BufferType,
            ColumnKeys.Layout,
            ColumnKeys.DeviceTime,
            ColumnKeys.OpToOpGap,
            ColumnKeys.OVERLAP,
            ColumnKeys.Cores,
            ColumnKeys.AVAILABLE_CORES,
            ColumnKeys.DEVICE_FW_START_CYCLE,
            ColumnKeys.DEVICE_FW_END_CYCLE,
            ColumnKeys.METAL_TRACE_ID,
            ColumnKeys.METAL_TRACE_REPLAY_SESSION_ID,
            ColumnKeys.Dram,
            ColumnKeys.DramPercent,
            ColumnKeys.Flops,
            ColumnKeys.FlopsPercent,
            ColumnKeys.MathFidelity,
            ColumnKeys.DeviceKernelDuration,
            ColumnKeys.BriscKernelDuration,
            ColumnKeys.NcriscKernelDuration,
            ColumnKeys.Trisc0KernelDuration,
            ColumnKeys.Trisc1KernelDuration,
            ColumnKeys.Trisc2KernelDuration,
            ColumnKeys.EriscKernelDuration,
            ColumnKeys.Hash,
            ColumnKeys.CacheHit,
            ColumnKeys.GlobalCallCount,
        ]);
    });

    it('includes Flags, Hash, and Cache Hit in eligible columns by default', () => {
        const eligibleColumns = getEligiblePerfColumns(buildFlags());

        expect(eligibleColumns.map((column) => column.key)).toContain(ColumnKeys.Flags);
        expect(eligibleColumns.map((column) => column.key)).toContain(ColumnKeys.Hash);
        expect(eligibleColumns.map((column) => column.key)).toContain(ColumnKeys.CacheHit);
        // Overlap is only measured on partitioned captures (#2240).
        expect(eligibleColumns.map((column) => column.key)).not.toContain(ColumnKeys.OVERLAP);
    });

    // tt-perf-report shows Sub Device on a capture with sub-devices, and Available Cores on any
    // partitioned capture: sub-devices, or more than one worker core budget (#2654).
    it.each([
        { hasSubDeviceIds: false, hasMultipleAvailableCoreBudgets: false, offered: false },
        { hasSubDeviceIds: true, hasMultipleAvailableCoreBudgets: false, offered: true },
        { hasSubDeviceIds: false, hasMultipleAvailableCoreBudgets: true, offered: true },
    ])(
        'offers the sub-device columns only on a partitioned capture (sub-devices: $hasSubDeviceIds, budgets: $hasMultipleAvailableCoreBudgets)',
        ({ hasSubDeviceIds, hasMultipleAvailableCoreBudgets, offered }) => {
            const keys = getEligiblePerfColumns(buildFlags({ hasSubDeviceIds, hasMultipleAvailableCoreBudgets })).map(
                (column) => column.key,
            );

            expect(keys.includes(ColumnKeys.SUB_DEVICE)).toBe(hasSubDeviceIds);
            expect(keys.includes(ColumnKeys.AVAILABLE_CORES)).toBe(offered);
        },
    );

    it('keeps locked columns visible even when hidden', () => {
        const visibleColumns = getVisiblePerfColumns(Columns, [ColumnKeys.OpCode, ColumnKeys.DeviceTime]);

        expect(visibleColumns.map((column) => column.key)).not.toContain(ColumnKeys.DeviceTime);
        expect(visibleColumns.map((column) => column.key)).toContain(ColumnKeys.OpCode);
    });

    it('recomputes OP Code footer span when Device and Type are hidden', () => {
        const visibleColumns = getVisiblePerfColumns(Columns, [ColumnKeys.Device, ColumnKeys.BufferType]);
        const footerColumns = getFooterColumns(visibleColumns);
        const opCodeFooter = footerColumns.find((column) => column.key === ColumnKeys.OpCode);

        // Category, Flags and Sub Device ID remain visible (footerSpan: 0), so OP Code still absorbs them.
        expect(opCodeFooter?.footerSpan).toBe(4);
        expect(footerColumns.map((column) => column.key)).not.toContain(ColumnKeys.Flags);
    });

    it('absorbs Category, Flags, Device, Sub Device ID, and Type into the OP Code footer span by default', () => {
        const footerColumns = getFooterColumns(Columns);
        const opCodeFooter = footerColumns.find((column) => column.key === ColumnKeys.OpCode);

        // Matches the static footerSpan on the OP Code definition, which documents the group.
        expect(opCodeFooter?.footerSpan).toBe(Columns.find((column) => column.key === ColumnKeys.OpCode)?.footerSpan);
        expect(opCodeFooter?.footerSpan).toBe(6);
        expect(footerColumns.map((column) => column.key)).not.toContain(ColumnKeys.OpCategory);
        expect(footerColumns.map((column) => column.key)).not.toContain(ColumnKeys.Flags);
        expect(footerColumns.map((column) => column.key)).not.toContain(ColumnKeys.Device);
        expect(footerColumns.map((column) => column.key)).not.toContain(ColumnKeys.BufferType);
    });
});
