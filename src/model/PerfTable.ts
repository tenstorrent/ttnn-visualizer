// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { BoundAnalysis, BoundType } from '../definitions/PerfTable';
import { OperationCategories } from '../definitions/StackedPerfTable';
import { PerfHeuristicFlag } from '../definitions/PerfHeuristics';
import { OpType } from '../definitions/Performance';
import { DeviceOperationLayoutTypes } from './APIData';
import { BufferType as BufferTypeEnum } from './BufferType';
import { AllocationFailure } from './AllocationFailure';
import { DramFallback } from './DramFallback';
import { L1PressureMetrics } from './L1Pressure';

export interface PerfTableRow {
    id: string;
    global_call_count: number;
    advice: string[];
    total_percent: string;
    bound: BoundType;
    op_code: string;
    raw_op_code: string;
    device: string;
    sub_device_id?: string | null;
    device_time: string;
    op_to_op_gap: string;
    cores: string;
    available_cores?: string | null;
    op_category?: string | null;
    bound_analysis?: string | null;
    // Blank unless tt-perf-report measured overlap on a partitioned capture (#2240).
    overlap?: string | null;
    dram: string;
    dram_percent: string;
    flops: string;
    flops_percent: string;
    math_fidelity: string;
    output_datatype: string;
    output_0_memory: string;
    input_0_datatype: string;
    input_1_datatype: string;
    dram_sharded: string;
    input_0_memory: string;
    input_1_memory: string;
    inner_dim_block_size: string;
    output_subblock_h: string;
    output_subblock_w: string;
    high_dispatch?: boolean;
    pm_ideal_ns: string;
    // Nullable: the backend reads these from the ops perf CSV with dict.get(), so they are absent
    // when the source CSV lacks the column (older Tracy captures).
    device_kernel_duration: string | null;
    brisc_kernel_duration: string | null;
    ncrisc_kernel_duration: string | null;
    trisc0_kernel_duration: string | null;
    trisc1_kernel_duration: string | null;
    trisc2_kernel_duration: string | null;
    erisc_kernel_duration: string | null;
    device_fw_start_cycle: string | null;
    device_fw_end_cycle: string | null;
    metal_trace_id: string | null;
    metal_trace_replay_session_id: string | null;
    op_type: OpType;
    op?: number;
    missing?: boolean;
    hash: string | null;
    cache_hit: boolean | null;
    // Merged reports only: the id of every per-device row this row stands for, its own
    // included, as tt-perf-report's merge grouped them (#2177). Absent when the row
    // stands only for itself.
    device_row_ids?: number[];
    // Absent unless the report has the counter's column, so a report without them is unchanged (#2330).
    hw_fpu_util?: number | null;
    hw_sfpu_util?: number | null;
    hw_math_util?: number | null;
    hw_packer_util?: number | null;
    hw_unpacker0_busy?: number | null;
    hw_unpacker1_busy?: number | null;
    hw_l1_bandwidth_util?: number | null;
    hw_noc_ring0_util?: number | null;
    hw_noc_ring1_util?: number | null;
    hw_grid_fpu_util?: number | null;
    hw_grid_sfpu_util?: number | null;
    hw_grid_math_util?: number | null;
}

export interface TypedPerfTableRow extends Omit<
    PerfTableRow,
    | 'id'
    | 'global_call_count'
    | 'total_percent'
    | 'device'
    | 'device_time'
    | 'op_to_op_gap'
    | 'cores'
    | 'available_cores'
    | 'op_category'
    | 'bound_analysis'
    | 'overlap'
    | 'dram'
    | 'dram_percent'
    | 'flops'
    | 'flops_percent'
    | 'dram_sharded'
    | 'bound'
    | 'pm_ideal_ns'
    | 'device_kernel_duration'
    | 'brisc_kernel_duration'
    | 'ncrisc_kernel_duration'
    | 'trisc0_kernel_duration'
    | 'trisc1_kernel_duration'
    | 'trisc2_kernel_duration'
    | 'erisc_kernel_duration'
> {
    id: number | null;
    global_call_count: number | null;
    total_percent: number | null;
    device: number | null;
    device_time: number | null;
    op_to_op_gap: number | null;
    cores: number | null;
    available_cores: number | null;
    op_category: OperationCategories | null;
    bound_analysis: BoundAnalysis | null;
    overlap: number | null;
    dram: number | null;
    dram_percent: number | null;
    flops: number | null;
    flops_percent: number | null;
    dram_sharded: boolean | null;
    bound: BoundType | null;
    pm_ideal_ns: number | null;
    device_kernel_duration: number | null;
    brisc_kernel_duration: number | null;
    ncrisc_kernel_duration: number | null;
    trisc0_kernel_duration: number | null;
    trisc1_kernel_duration: number | null;
    trisc2_kernel_duration: number | null;
    erisc_kernel_duration: number | null;
    // Next two extracted from input_0_memory
    buffer_type: BufferTypeEnum | null;
    layout: DeviceOperationLayoutTypes | null;
    isFirstHashOccurrence: boolean;
    l1_fullness_percent: number | null;
    l1_free_segments: number | null;
    l1_largest_free: number | null;
    l1_largest_free_percent: number | null;
    // The linked operation's recorded allocation failure. The row itself ran: only an
    // earlier device operation of a failed operation has a perf row.
    allocation_failure: AllocationFailure | null;
    // The linked operation's likely DRAM fallback, from `GET /api/dram-fallbacks`: the server's
    // port of `getDramFallbacks`.
    dram_fallback: DramFallback | null;
    heuristicFlags?: PerfHeuristicFlag[];
    heuristicFlagDetails?: Partial<Record<PerfHeuristicFlag, string>>;
    // Set where the low-utilisation check reads the row, but its ideal time is the perf model's placeholder.
    hasUtilisationUnknownNote?: boolean;
}

/** Per-operation data from the linked memory report, keyed by its operation id. */
export interface LinkedOperationData {
    l1PressureByOpId: Map<number, L1PressureMetrics> | null;
    allocationFailureByOpId: Map<number, AllocationFailure> | null;
    dramFallbackByOpId: Map<number, DramFallback> | null;
}

/** The row fields `enrichRowData` fills from `LinkedOperationData`, for a row with none. */
export const EMPTY_LINKED_OPERATION_FIELDS = Object.freeze({
    l1_fullness_percent: null,
    l1_free_segments: null,
    l1_largest_free: null,
    l1_largest_free_percent: null,
    allocation_failure: null,
    dram_fallback: null,
} satisfies Pick<
    TypedPerfTableRow,
    | 'l1_fullness_percent'
    | 'l1_free_segments'
    | 'l1_largest_free'
    | 'l1_largest_free_percent'
    | 'allocation_failure'
    | 'dram_fallback'
>);

export const signpostRowDefaults = Object.freeze({
    global_call_count: null,
    sub_device_id: null,
    available_cores: null,
    op_category: null,
    bound_analysis: null,
    overlap: null,
    device_fw_start_cycle: null,
    device_fw_end_cycle: null,
    metal_trace_id: null,
    metal_trace_replay_session_id: null,
    total_percent: null,
    device_time: null,
    op_to_op_gap: null,
    cores: null,
    dram: null,
    dram_percent: null,
    flops: null,
    flops_percent: null,
    advice: [],
    bound: null,
    math_fidelity: '',
    output_datatype: '',
    output_0_memory: '',
    input_0_datatype: '',
    input_1_datatype: '',
    dram_sharded: null,
    input_0_memory: '',
    input_1_memory: '',
    inner_dim_block_size: '',
    output_subblock_h: '',
    output_subblock_w: '',
    pm_ideal_ns: null,
    device_kernel_duration: null,
    brisc_kernel_duration: null,
    ncrisc_kernel_duration: null,
    trisc0_kernel_duration: null,
    trisc1_kernel_duration: null,
    trisc2_kernel_duration: null,
    erisc_kernel_duration: null,
    op_type: OpType.SIGNPOST,
    device: null,
    layout: null,
    buffer_type: null,
    hash: null,
    cache_hit: null,
    isFirstHashOccurrence: true,
    ...EMPTY_LINKED_OPERATION_FIELDS,
});
