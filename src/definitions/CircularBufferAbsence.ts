// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Why an operation, or one device operation it launched, has no circular buffers to show.
 * `NO_GRAPH` and `NOT_LAUNCHED` only ever describe the whole operation.
 */
export enum CircularBufferAbsence {
    NO_GRAPH = 'no_graph',
    NOT_LAUNCHED = 'not_launched',
    LAUNCH_FAILED = 'launch_failed',
    CACHED = 'cached',
    // The capture predates `program_cache_hit`, so a cached program is likely, not certain.
    LIKELY_CACHED = 'likely_cached',
    // None recorded and no single cause known, which does not mean it uses none.
    NOT_RECORDED = 'not_recorded',
}

export const CIRCULAR_BUFFER_ABSENCE_REASONS: Readonly<Record<CircularBufferAbsence, string>> = {
    [CircularBufferAbsence.NO_GRAPH]:
        'This report has no captured graph for this operation, so its use of circular buffers is unknown.',
    [CircularBufferAbsence.NOT_LAUNCHED]:
        'This operation ran no program on the device, so it has no circular buffers to show.',
    [CircularBufferAbsence.LAUNCH_FAILED]:
        "This operation's launch failed, and tt-metal recorded no circular buffers for it.",
    [CircularBufferAbsence.CACHED]:
        "This operation ran from the program cache, so tt-metal didn't record any circular buffers it may use.",
    [CircularBufferAbsence.LIKELY_CACHED]:
        'tt-metal recorded no circular buffers for this operation, most likely because it ran from the program cache.',
    [CircularBufferAbsence.NOT_RECORDED]:
        'tt-metal recorded no circular buffers for this operation, so its use of them is unknown.',
};

export const getPartialCircularBuffersNote = (recordedCount: number, launchCount: number): string =>
    `tt-metal recorded circular buffers for only ${recordedCount} of this operation's ${launchCount} device operations.`;
