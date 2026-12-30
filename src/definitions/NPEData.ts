// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { ReportLoadFailureReason } from './EventLogEvent';
import { NPE_SIMULATION } from './FigureSources';

export const MIN_SUPPORTED_VERSION = '1.0.0';
export const LEGACY_VISUALIZER_VERSION = '0.32.3'; // Version of the visualizer that supports pre-version data format

// Shared React Query key prefixes for NPE hooks and NPEFileLoader cache bust (#861).
export const NPE_QUERY_KEY = 'fetch-npe';
export const NPE_SUMMARY_QUERY_KEY = 'npe-summary';
export const NPE_WINDOW_QUERY_KEY = 'npe-window';

// Where a trace the windowed view reads lives: the uploaded NPE report, or a trace in
// the active performance report's `npe_viz` folder, named in the URL (#2461).
export enum NpeTraceOrigin {
    UPLOAD = 'upload',
    PERFORMANCE_REPORT = 'performance_report',
}

// What the NPE view says about the chip's SoC descriptor (#1776, #1847).
export const SOC_DESCRIPTOR_UNUSABLE_TITLE = 'Unusable SoC descriptor in report';
export const SOC_DESCRIPTOR_GRID_MISMATCH_TITLE = 'SoC descriptor does not match this report';
export const UNSUPPORTED_ARCHITECTURE_TITLE = 'Unsupported architecture';
export const NO_ETHERNET_OR_PCIE_TAG = 'No Ethernet or PCIe';
// Stand in for the timeline scrubber on a trace of one timestep, on each scale
export const SINGLE_TIMESTEP_LABEL = 'Timestep 0';
export const SINGLE_TIMESTEP_CYCLE_LABEL = 'Cycle 0';
export const NO_ETHERNET_OR_PCIE_EXPLANATION =
    'This SoC descriptor lists no Ethernet or PCIe tiles, as on an emulation model.';

// One note beside each place that shows link figures, so they never read as measured.
export const TIMELINE_FIGURES_NOTE = `From ${NPE_SIMULATION}`;
export const TRANSFER_PERCENTAGES_NOTE = `Percentages are link demand in ${NPE_SIMULATION}. A core's own ports (_IN, _OUT) are given in percent of a link's bandwidth too, but a port can carry less, so it can be full below 100%.`;
// The colors are `calculateLinkCongestionColor`'s: the ends of its two ramps, and the grey of an unknown demand.
export const LINK_COLORS_NOTE = `Link colors show demand in ${NPE_SIMULATION}, from green (low) to red (high); grey is unknown`;
export const ALTERNATE_LINK_COLORS_NOTE = `Link colors show demand in ${NPE_SIMULATION}, from blue (low) to orange (high); grey is unknown`;

export enum NPEValidationError {
    OK,
    DEFAULT,
    INVALID_NPE_VERSION,
    INVALID_JSON,
    INVALID_NPE_DATA,
    EMPTY_NPE_TRACE,
}

export const NPE_LOAD_FAILURE_REASON_BY_VALIDATION_ERROR: Record<NPEValidationError, ReportLoadFailureReason | null> = {
    [NPEValidationError.OK]: null,
    [NPEValidationError.DEFAULT]: null,
    [NPEValidationError.INVALID_NPE_VERSION]: ReportLoadFailureReason.UNSUPPORTED_VERSION,
    [NPEValidationError.INVALID_JSON]: ReportLoadFailureReason.PARSE_ERROR,
    [NPEValidationError.INVALID_NPE_DATA]: ReportLoadFailureReason.PARSE_ERROR,
    [NPEValidationError.EMPTY_NPE_TRACE]: ReportLoadFailureReason.OTHER,
};

/** Discriminant on synthetic client 422 bodies — parse vs shape must not share one UI label. */
export enum NpeClientErrorKind {
    PARSE = 'parse',
    SHAPE = 'shape',
}

export interface NpeClientErrorBody {
    kind: NpeClientErrorKind;
}
