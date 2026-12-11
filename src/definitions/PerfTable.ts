// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

export interface ColumnDefinition {
    name: string;
    key: ColumnKeys;
    colour?: string;
    unit?: string;
    decimals?: number;
    sortable?: boolean;
    filterable?: boolean;
    footerSpan?: number;
}

// Mirrored as `BoundType` in `backend/ttnn_visualizer/agent/perf_flags.py`.
export enum BoundType {
    BOTH = 'BOTH',
    DRAM = 'DRAM',
    FLOP = 'FLOP',
    SLOW = 'SLOW',
    HOST = 'HOST',
}

// Which roofline model tt-perf-report ran for an op ("Bound Analysis" column). Without it a blank
// DRAM % or Bound reads the same whether the op was never analysed or measured and found fine
// (#2048). Mirrored as `BoundAnalysis` in `backend/ttnn_visualizer/agent/perf_flags.py`.
export enum BoundAnalysis {
    FULL = 'full',
    FLOPS_ONLY = 'flops_only',
    NONE = 'none',
}

// tt-perf-report's DRAM % / FLOPs % cut-off for a DRAM or FLOP bound; below it on both, a fully
// analysed op is SLOW. A literal in its perf_report.py, mirrored here only to explain the result.
export const ROOFLINE_BOUND_THRESHOLD_PERCENT = 65;

export const MarkerColours = [
    'rgb(0, 128, 128)',
    'rgb(255, 215, 0)',
    'rgb(31, 119, 180)',
    'rgb(255, 69, 0)',
    'rgb(44, 160, 44)',
    'rgb(227, 119, 194)',
    'rgb(75, 0, 130)',
    'rgb(255, 127, 14)',
    'rgb(154, 205, 50)',
    'rgb(0, 191, 255)',
    'rgb(214, 39, 40)',
    'rgb(255, 105, 180)',
    'rgb(188, 189, 34)',
    'rgb(148, 103, 189)',
    'rgb(40, 108, 26)',
    'rgb(255, 187, 120)',
    'rgb(196, 156, 148)',
    'rgb(23, 190, 207)',
    'rgb(199, 199, 199)',
    'rgb(128, 0, 128)',
    'rgb(219, 219, 141)',
    'rgb(82, 84, 163)',
    'rgb(255, 152, 150)',
    'rgb(156, 158, 222)',
    'rgb(107, 110, 207)',
    'rgb(247, 182, 210)',
    'rgb(158, 218, 229)',
    'rgb(197, 176, 213)',
    'rgb(140, 86, 75)',
    'rgb(255, 127, 14)',
    'rgb(57, 59, 121)',
];

export interface Marker {
    opCode: string;
    colour: (typeof MarkerColours)[number];
}

export enum ColumnKeys {
    Id = 'id',
    TotalPercent = 'total_percent',
    Bound = 'bound',
    OpCode = 'op_code',
    OpCategory = 'op_category',
    Flags = 'heuristicFlags',
    Device = 'device',
    BufferType = 'buffer_type',
    DeviceTime = 'device_time',
    Layout = 'layout',
    OpToOpGap = 'op_to_op_gap',
    Cores = 'cores',
    AVAILABLE_CORES = 'available_cores',
    DEVICE_FW_START_CYCLE = 'device_fw_start_cycle',
    DEVICE_FW_END_CYCLE = 'device_fw_end_cycle',
    METAL_TRACE_ID = 'metal_trace_id',
    METAL_TRACE_REPLAY_SESSION_ID = 'metal_trace_replay_session_id',
    Dram = 'dram',
    DramPercent = 'dram_percent',
    Flops = 'flops',
    FlopsPercent = 'flops_percent',
    MathFidelity = 'math_fidelity',
    OP = 'op',
    HighDispatch = 'high_dispatch',
    GlobalCallCount = 'global_call_count',
    SUB_DEVICE = 'sub_device_id',
    OVERLAP = 'overlap',
    Hash = 'hash',
    CacheHit = 'cache_hit',
    L1Fullness = 'l1_fullness_percent',
    DeviceKernelDuration = 'device_kernel_duration',
    BriscKernelDuration = 'brisc_kernel_duration',
    NcriscKernelDuration = 'ncrisc_kernel_duration',
    Trisc0KernelDuration = 'trisc0_kernel_duration',
    Trisc1KernelDuration = 'trisc1_kernel_duration',
    Trisc2KernelDuration = 'trisc2_kernel_duration',
    EriscKernelDuration = 'erisc_kernel_duration',
    // Row keys the backend adds only to a report with hardware counter columns (#2371).
    HW_FPU_UTIL = 'hw_fpu_util',
    HW_SFPU_UTIL = 'hw_sfpu_util',
    HW_MATH_UTIL = 'hw_math_util',
    HW_PACKER_UTIL = 'hw_packer_util',
    HW_UNPACKER0_BUSY = 'hw_unpacker0_busy',
    HW_UNPACKER1_BUSY = 'hw_unpacker1_busy',
    HW_L1_BANDWIDTH_UTIL = 'hw_l1_bandwidth_util',
    HW_NOC_RING0_UTIL = 'hw_noc_ring0_util',
    HW_NOC_RING1_UTIL = 'hw_noc_ring1_util',
    HW_GRID_FPU_UTIL = 'hw_grid_fpu_util',
    HW_GRID_SFPU_UTIL = 'hw_grid_sfpu_util',
    HW_GRID_MATH_UTIL = 'hw_grid_math_util',
}

export const Columns: ColumnDefinition[] = [
    { name: 'ID', key: ColumnKeys.Id, sortable: true },
    { name: 'Total %', key: ColumnKeys.TotalPercent, unit: '%', decimals: 1, sortable: true },
    { name: 'Bound', key: ColumnKeys.Bound, colour: 'yellow' },
    {
        name: 'OP Code',
        key: ColumnKeys.OpCode,
        colour: 'blue',
        sortable: true,
        filterable: true,
        // Absorbs Category + Flags + Device + Sub Device + Type (all footerSpan: 0) — keep in sync
        // with getFooterColumns.
        footerSpan: 6,
    },
    { name: 'Category', key: ColumnKeys.OpCategory, sortable: true, footerSpan: 0 },
    { name: 'Flags', key: ColumnKeys.Flags, footerSpan: 0 },
    { name: 'Device', key: ColumnKeys.Device, footerSpan: 0 },
    { name: 'Sub Device', key: ColumnKeys.SUB_DEVICE, filterable: true, footerSpan: 0 },
    { name: 'Type', key: ColumnKeys.BufferType, sortable: true, filterable: true, footerSpan: 0 },
    { name: 'Layout', key: ColumnKeys.Layout, sortable: true, filterable: true },
    { name: 'Device Time', key: ColumnKeys.DeviceTime, unit: 'µs', decimals: 0, sortable: true },
    { name: 'Op-to-Op Gap', key: ColumnKeys.OpToOpGap, colour: 'red', unit: 'µs', decimals: 0, sortable: true },
    // Device time other ops on the same device had already covered; shown only on partitioned
    // captures where tt-perf-report measured some (#2240). No footer total: merged devices' rows
    // each take one device's timing, so their overlap does not add up.
    { name: 'Overlap', key: ColumnKeys.OVERLAP, unit: 'µs', decimals: 0, sortable: true },
    { name: 'Cores', key: ColumnKeys.Cores, colour: 'green', sortable: true },
    { name: 'Available Cores', key: ColumnKeys.AVAILABLE_CORES, sortable: true },
    { name: 'FW Start Cycle', key: ColumnKeys.DEVICE_FW_START_CYCLE, sortable: true },
    { name: 'FW End Cycle', key: ColumnKeys.DEVICE_FW_END_CYCLE, sortable: true },
    { name: 'Metal Trace ID', key: ColumnKeys.METAL_TRACE_ID, sortable: true },
    { name: 'Metal Trace Replay Session ID', key: ColumnKeys.METAL_TRACE_REPLAY_SESSION_ID, sortable: true },
    { name: 'DRAM', key: ColumnKeys.Dram, colour: 'yellow', unit: 'GB/s', decimals: 1, sortable: true },
    { name: 'DRAM %', key: ColumnKeys.DramPercent, colour: 'yellow', unit: '%', decimals: 1, sortable: true },
    { name: 'FLOPS', key: ColumnKeys.Flops, unit: 'TFLOPS', decimals: 1, sortable: true },
    { name: 'FLOPS %', key: ColumnKeys.FlopsPercent, unit: '%', decimals: 1, sortable: true },
    { name: 'Math Fidelity', key: ColumnKeys.MathFidelity, colour: 'cyan' },
    // Per-RISC kernel durations (#1518). Stored in µs (converted from the raw ns CSV values in
    // enrichRowData); 2dp keeps sub-microsecond contributions legible alongside Device Time.
    { name: 'Kernel Duration', key: ColumnKeys.DeviceKernelDuration, unit: 'µs', decimals: 2, sortable: true },
    { name: 'BRISC', key: ColumnKeys.BriscKernelDuration, unit: 'µs', decimals: 2, sortable: true },
    { name: 'NCRISC', key: ColumnKeys.NcriscKernelDuration, unit: 'µs', decimals: 2, sortable: true },
    { name: 'TRISC_0', key: ColumnKeys.Trisc0KernelDuration, unit: 'µs', decimals: 2, sortable: true },
    { name: 'TRISC_1', key: ColumnKeys.Trisc1KernelDuration, unit: 'µs', decimals: 2, sortable: true },
    { name: 'TRISC_2', key: ColumnKeys.Trisc2KernelDuration, unit: 'µs', decimals: 2, sortable: true },
    { name: 'ERISC', key: ColumnKeys.EriscKernelDuration, unit: 'µs', decimals: 2, sortable: true },
    { name: 'Hash', key: ColumnKeys.Hash },
    { name: 'Cache Hit', key: ColumnKeys.CacheHit, colour: 'magenta', filterable: true },
];

export const L1PressureColumns: ColumnDefinition[] = [
    { name: 'L1 Usage %', key: ColumnKeys.L1Fullness, unit: '%', decimals: 1, sortable: true },
];

// Each unit's average across the op's cores; the full-grid columns also count idle cores.
export const HardwareCounterColumns: ColumnDefinition[] = [
    { name: 'HW FPU', key: ColumnKeys.HW_FPU_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW SFPU', key: ColumnKeys.HW_SFPU_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW MATH', key: ColumnKeys.HW_MATH_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW Packer', key: ColumnKeys.HW_PACKER_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW Unpacker 0', key: ColumnKeys.HW_UNPACKER0_BUSY, unit: '%', decimals: 1, sortable: true },
    { name: 'HW Unpacker 1', key: ColumnKeys.HW_UNPACKER1_BUSY, unit: '%', decimals: 1, sortable: true },
    { name: 'HW L1 BW', key: ColumnKeys.HW_L1_BANDWIDTH_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW NoC Ring 0', key: ColumnKeys.HW_NOC_RING0_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW NoC Ring 1', key: ColumnKeys.HW_NOC_RING1_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW FPU Full Grid', key: ColumnKeys.HW_GRID_FPU_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW SFPU Full Grid', key: ColumnKeys.HW_GRID_SFPU_UTIL, unit: '%', decimals: 1, sortable: true },
    { name: 'HW MATH Full Grid', key: ColumnKeys.HW_GRID_MATH_UTIL, unit: '%', decimals: 1, sortable: true },
];

export const HARDWARE_COUNTER_COLUMN_KEYS: ReadonlySet<ColumnKeys> = new Set(
    HardwareCounterColumns.map((column) => column.key),
);

export const LOCKED_PERF_COLUMN_KEYS: ColumnKeys[] = [ColumnKeys.Id, ColumnKeys.OpCode];

// The tensor drawer's disabled reason and its empty state, for a row no memory report operation launched.
// No full stop: the reason is a tooltip fragment, and the empty state adds its own.
export const NO_LINKED_OPERATION_TEXT = 'No linked memory report operation for this row';
// The drawer's tensor section when its operation's detail did not load. No full stop, as above.
export const OPERATION_TENSORS_LOADING_TEXT = "Loading the operation's tensors";
export const OPERATION_TENSORS_UNAVAILABLE_TEXT = "Could not load this operation's tensors";

export const DISPLAY_COLUMNS_LABEL = 'Display columns';

// L1 pressure is computed from the active memory report's buffers (op-id sync and buffer
// lookups are both keyed to that report), so it cannot be attributed per comparison report.
// ColumnKeys.L1Fullness is intentionally excluded here — comparison sub-rows render an empty
// L1 cell rather than the active report's numbers misattributed to another report.
export const comparisonKeys: ReadonlySet<ColumnKeys> = new Set([
    ColumnKeys.Bound,
    ColumnKeys.BufferType,
    ColumnKeys.Cores,
    ColumnKeys.AVAILABLE_CORES,
    ColumnKeys.Device,
    ColumnKeys.SUB_DEVICE,
    ColumnKeys.DeviceTime,
    ColumnKeys.Dram,
    ColumnKeys.DramPercent,
    ColumnKeys.Flops,
    ColumnKeys.FlopsPercent,
    ColumnKeys.GlobalCallCount,
    ColumnKeys.HighDispatch,
    ColumnKeys.Layout,
    ColumnKeys.MathFidelity,
    ColumnKeys.OpCode,
    ColumnKeys.OpCategory,
    ColumnKeys.Flags,
    ColumnKeys.OpToOpGap,
    ColumnKeys.OVERLAP,
    ColumnKeys.TotalPercent,
    ColumnKeys.DeviceKernelDuration,
    ColumnKeys.BriscKernelDuration,
    ColumnKeys.NcriscKernelDuration,
    ColumnKeys.Trisc0KernelDuration,
    ColumnKeys.Trisc1KernelDuration,
    ColumnKeys.Trisc2KernelDuration,
    ColumnKeys.EriscKernelDuration,
    ColumnKeys.Hash,
    ColumnKeys.CacheHit,
    ...HARDWARE_COUNTER_COLUMN_KEYS,
]);

export type PerfTableFilters = Partial<Record<ColumnKeys, string>> | null;

// Mirrored as `RepeatCacheOutcome` in `backend/ttnn_visualizer/agent/perf_flags.py`.
export enum RepeatCacheOutcome {
    HIT = 'hit',
    MISS = 'miss',
    UNRECORDED = 'unrecorded',
}
