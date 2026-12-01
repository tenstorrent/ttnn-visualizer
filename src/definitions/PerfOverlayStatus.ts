// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Availability ("is a perf report loaded at all") and linkage ("do its ops
// overlap this graph") are separate so the tooltip can tell the user which of
// the two is missing.
export enum PerfOverlayStatus {
    UNAVAILABLE,
    UNLINKED,
    READY,
}

// Read wherever the graph names an op's missing perf data. One constant because
// they describe the same absence, and drift between them would read as two
// different states.
export const NO_PERF_DATA_LABEL = 'No perf data';

export const NO_PERF_BAR_LABEL = `No bar: ${NO_PERF_DATA_LABEL}`;

// Shared by every perf-gated switch: an unmatched report is the same absence for each.
const UNLINKED_PERF_TOOLTIP = "Loaded performance report doesn't match this graph (no operations in common).";

export const PERF_OVERLAY_TOOLTIP: Record<PerfOverlayStatus, string> = {
    [PerfOverlayStatus.UNAVAILABLE]: 'Load a performance report to enable perf overlay.',
    [PerfOverlayStatus.UNLINKED]: UNLINKED_PERF_TOOLTIP,
    [PerfOverlayStatus.READY]: 'Size and colour a bar on each node by per-op kernel duration.',
};

// Same statuses gate the critical path: both read per-op durations, so a report
// that can't feed the bars can't weigh the path either. #1613
export const CRITICAL_PATH_TOOLTIP: Record<PerfOverlayStatus, string> = {
    [PerfOverlayStatus.UNAVAILABLE]: 'Load a performance report to enable critical-path highlighting.',
    [PerfOverlayStatus.UNLINKED]: UNLINKED_PERF_TOOLTIP,
    [PerfOverlayStatus.READY]: 'Trace the longest cumulative-duration path through the graph.',
};

// And the slowest-operations list, which ranks the same durations. #1612
export const HOT_OPS_TOOLTIP: Record<PerfOverlayStatus, string> = {
    [PerfOverlayStatus.UNAVAILABLE]: 'Load a performance report to list the slowest operations.',
    [PerfOverlayStatus.UNLINKED]: UNLINKED_PERF_TOOLTIP,
    [PerfOverlayStatus.READY]: 'List the slowest operations by kernel duration; click one to select it.',
};
