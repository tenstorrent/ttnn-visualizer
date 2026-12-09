// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { DeviceArchitecture } from '../../src/definitions/DeviceArchitecture';
import {
    HARDWARE_COUNTER_CAPTURE_FLAG,
    HardwareCounterAbsence,
    HardwareCounterFamily,
    HardwareCounterMeasure,
    HardwareCounterUnit,
} from '../../src/definitions/HardwareCounters';
import {
    HardwareCounterFamilyReading,
    HardwareCounterGridReading,
    HardwareCounterReading,
    HardwareCounterUnitReading,
    OperationHardwareCounters,
} from '../../src/model/HardwareCounters';
import { INPUT_STARVED_STALLS, NO_COMPUTE_KERNEL_STALLS, UNRECORDED_STALLS } from './pipelineStallFixtures';

// Shaped as `/api/performance/counters/<perf_id>` answers a row of a Blackhole capture, for the panel's specs.
export const hint = (groups: string) => `filled when the capture ran with ${HARDWARE_COUNTER_CAPTURE_FLAG}=${groups}`;
export const PACK_HINT = hint('pack');
export const L1_1_HINT = hint('l1_1');
export const NOC_RING1_HINT = hint('l1_1 or =l1_3');

export const reading = (label: string, overrides: Partial<HardwareCounterReading> = {}): HardwareCounterReading => ({
    label,
    measure: HardwareCounterMeasure.PERCENT,
    min: null,
    median: null,
    max: null,
    avg: null,
    absence: null,
    fill_hint: null,
    ...overrides,
});

const measured = (min: number, avg: number, max: number) => ({ min, median: avg, max, avg });

const unit = (
    unitKey: HardwareCounterUnit,
    family: HardwareCounterFamily,
    label: string,
    overrides: Partial<HardwareCounterReading> = {},
): HardwareCounterUnitReading => ({
    ...reading(label, overrides),
    unit: unitKey,
    family,
});

const family = (
    familyKey: HardwareCounterFamily,
    metrics: HardwareCounterReading[],
    fillHint: string,
): HardwareCounterFamilyReading => ({ family: familyKey, captured: true, fill_hint: fillHint, metrics });

const grid = (unitKey: HardwareCounterUnit, value: number | null): HardwareCounterGridReading => ({
    unit: unitKey,
    column: `Avg ${unitKey === HardwareCounterUnit.MATH ? 'Math' : unitKey.toUpperCase()} util on full grid (%)`,
    value,
});

// Shaped as the route answers a Blackhole capture of fpu, pack, unpack, instrn and l1_0: all nine units, NoC ring 1
// not captured, the three full-grid figures, and every family captured with its per-label absences.
export const MATMUL: OperationHardwareCounters = {
    perf_id: 2,
    has_counters: true,
    op_has_counters: true,
    architecture: DeviceArchitecture.BLACKHOLE,
    device_id: 0,
    has_compute_kernel: true,
    units: [
        unit(HardwareCounterUnit.FPU, HardwareCounterFamily.COMPUTE, 'FPU Util', {
            min: 8.879,
            median: 9.4,
            max: 9.887,
            avg: 9.396,
        }),
        unit(HardwareCounterUnit.SFPU, HardwareCounterFamily.COMPUTE, 'SFPU Util', measured(0, 0, 0)),
        unit(HardwareCounterUnit.MATH, HardwareCounterFamily.COMPUTE, 'MATH Util', {
            min: 8.879,
            median: 9.4,
            max: 9.887,
            avg: 9.396,
        }),
        unit(HardwareCounterUnit.PACKER, HardwareCounterFamily.PACK, 'Packer Utilization', measured(7.5, 8, 8.5)),
        unit(
            HardwareCounterUnit.UNPACKER0,
            HardwareCounterFamily.UNPACK,
            'Unpacker0 Busy T0 Util',
            measured(7.5, 8, 9),
        ),
        unit(
            HardwareCounterUnit.UNPACKER1,
            HardwareCounterFamily.UNPACK,
            'Unpacker1 Busy T0 Util',
            measured(3, 3, 3.5),
        ),
        unit(
            HardwareCounterUnit.L1_BANDWIDTH,
            HardwareCounterFamily.L1_PORTS,
            'L1 Total Bandwidth Util',
            measured(4.5, 5.5, 7),
        ),
        unit(HardwareCounterUnit.NOC_RING0, HardwareCounterFamily.NOC_RING, 'NOC Ring 0 Util', measured(4.5, 5.5, 9.5)),
        unit(HardwareCounterUnit.NOC_RING1, HardwareCounterFamily.NOC_RING, 'NOC Ring 1 Util', {
            absence: HardwareCounterAbsence.NOT_CAPTURED,
            fill_hint: NOC_RING1_HINT,
        }),
    ],
    full_grid: [
        grid(HardwareCounterUnit.FPU, 5.994),
        grid(HardwareCounterUnit.SFPU, 0),
        grid(HardwareCounterUnit.MATH, 5.994),
    ],
    families: [
        family(
            HardwareCounterFamily.COMPUTE,
            [
                reading('FPU Util', { min: 8.879, median: 9.4, max: 9.887, avg: 9.396 }),
                reading('FPU Execution Efficiency', {
                    measure: HardwareCounterMeasure.RATIO,
                    min: 0.5,
                    median: 0.6,
                    max: 0.7,
                    avg: 0.61234,
                }),
            ],
            hint('fpu'),
        ),
        family(
            HardwareCounterFamily.UNPACK,
            [
                reading('Unpacker0 Busy T0 Util', measured(7.5, 8, 9)),
                reading('SrcB Write Actual Efficiency', measured(40, 50, 60)),
            ],
            hint('unpack'),
        ),
        family(
            HardwareCounterFamily.PACK,
            [
                reading('Packer Utilization', measured(7.5, 8, 8.5)),
                reading('Packer Engine 0 Util', { absence: HardwareCounterAbsence.NOT_ON_ARCHITECTURE }),
            ],
            PACK_HINT,
        ),
        family(
            HardwareCounterFamily.L1_PORTS,
            [
                reading('L1 Total Bandwidth Util', measured(4.5, 5.5, 7)),
                reading('L1 Packer Port 8 Util', {
                    absence: HardwareCounterAbsence.NOT_CAPTURED,
                    fill_hint: L1_1_HINT,
                }),
            ],
            hint('l1_0,l1_1'),
        ),
        family(
            HardwareCounterFamily.NOC_RING,
            [
                reading('NOC Ring 0 Util', measured(4.5, 5.5, 9.5)),
                reading('NOC Ring 1 Util', { absence: HardwareCounterAbsence.NOT_CAPTURED, fill_hint: NOC_RING1_HINT }),
            ],
            hint('l1_0,l1_1'),
        ),
        family(
            HardwareCounterFamily.INSTRUCTION_ISSUE,
            [reading('T0 Instrn Issue Rate', measured(1, 2, 3))],
            hint('instrn'),
        ),
        family(HardwareCounterFamily.STALLS, [reading('Thread 0 Stall Rate', measured(10, 20, 30))], hint('instrn')),
    ],
    performance_model: { fpu_util: 6.251 },
    stalls: INPUT_STARVED_STALLS,
};

export const noValue = (label: string): HardwareCounterReading => ({
    ...reading(label),
    absence: HardwareCounterAbsence.NO_VALUE,
});

export const withNoValues = (readings: HardwareCounterReading[]) =>
    readings.map((metric) => (metric.absence === null ? noValue(metric.label) : metric));

// A concat: no compute kernel, so every label of the capture reads no value, and so does each full-grid figure.
export const CONCAT: OperationHardwareCounters = {
    ...MATMUL,
    perf_id: 10,
    op_has_counters: false,
    has_compute_kernel: false,
    units: MATMUL.units.map((metric) => (metric.absence === null ? { ...metric, ...noValue(metric.label) } : metric)),
    full_grid: MATMUL.full_grid.map((figure) => ({ ...figure, value: null })),
    families: MATMUL.families.map((familyReading) => ({
        ...familyReading,
        metrics: withNoValues(familyReading.metrics),
    })),
    performance_model: { fpu_util: null },
    stalls: NO_COMPUTE_KERNEL_STALLS,
};

// A compute op whose counters were never recorded, as when the profiler's buffer filled.
export const UNRECORDED: OperationHardwareCounters = { ...CONCAT, has_compute_kernel: true, stalls: UNRECORDED_STALLS };
