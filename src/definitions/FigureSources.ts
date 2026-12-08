// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/** Where a figure the app shows comes from. Every view names a source through these, so the terms can't drift. */
export enum FigureSource {
    DEVICE_PROFILER = 'device_profiler',
    OP_METADATA = 'op_metadata',
    PERFORMANCE_MODEL = 'performance_model',
}

export const FIGURE_SOURCE_LABELS: Record<FigureSource, string> = {
    [FigureSource.DEVICE_PROFILER]: 'device-profiler timing',
    [FigureSource.OP_METADATA]: 'op metadata',
    [FigureSource.PERFORMANCE_MODEL]: "tt-metal's performance model",
};
