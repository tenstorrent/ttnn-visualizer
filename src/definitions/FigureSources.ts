// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/** Where a figure comes from, defined once so views that name a source use the same words. */
export enum FigureSource {
    DEVICE_PROFILER = 'device_profiler',
    OP_METADATA = 'op_metadata',
    PERFORMANCE_MODEL = 'performance_model',
    NPE_SIMULATION = 'npe_simulation',
    TRACED_BYTES = 'traced_bytes',
}

export const FIGURE_SOURCE_LABELS: Record<FigureSource, string> = {
    [FigureSource.DEVICE_PROFILER]: 'device-profiler timing',
    [FigureSource.OP_METADATA]: 'op metadata',
    [FigureSource.PERFORMANCE_MODEL]: "tt-metal's performance model",
    [FigureSource.NPE_SIMULATION]: "tt-npe's simulation",
    [FigureSource.TRACED_BYTES]: 'traced bytes',
};

export const DEVICE_PROFILER_TIMING = FIGURE_SOURCE_LABELS[FigureSource.DEVICE_PROFILER];
export const OP_METADATA = FIGURE_SOURCE_LABELS[FigureSource.OP_METADATA];
export const PERFORMANCE_MODEL = FIGURE_SOURCE_LABELS[FigureSource.PERFORMANCE_MODEL];
export const NPE_SIMULATION = FIGURE_SOURCE_LABELS[FigureSource.NPE_SIMULATION];
export const TRACED_BYTES = FIGURE_SOURCE_LABELS[FigureSource.TRACED_BYTES];

// The ratio `getCoreUtilization` computes, named for the model behind it so it never reads as measured.
export const MODEL_UTILIZATION_TITLE = 'Performance-Model Utilization';
export const MODEL_UTILIZATION_LABEL = 'Performance-model utilization';
// The same name as the perf flags spell it, to match their own "utilisation" labels.
export const MODEL_UTILIZATION_FLAG_LABEL = 'Performance-model utilisation';

// The ratio described in prose and exactly, side by side so a change to its formula reaches both.
export const MODEL_UTILIZATION_BASIS = `compares the op's time with the ideal time from ${PERFORMANCE_MODEL}`;
export const MODEL_UTILIZATION_FORMULA = `ideal time (${PERFORMANCE_MODEL}) ÷ device kernel duration (${DEVICE_PROFILER_TIMING}) × available cores ÷ used cores`;

// How tt-npe gets its NoC link figures and its DRAM figure, side by side so neither reads as the other.
export const NPE_SIMULATION_BASIS = `From ${NPE_SIMULATION} of the traced transfers.`;
export const NPE_DRAM_BASIS = `Computed from ${TRACED_BYTES} against tt-npe's modelled DRAM peak.`;
