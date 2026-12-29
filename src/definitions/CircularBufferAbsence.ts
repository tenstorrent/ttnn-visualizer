// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/** Why an operation, or one device operation it launched, has no circular buffers to show. */
export enum CircularBufferAbsence {
    NO_GRAPH = 'no_graph',
    NOT_LAUNCHED = 'not_launched',
    LAUNCH_FAILED = 'launch_failed',
    CACHED = 'cached',
    // The capture predates `program_cache_hit`, so a cached program is likely, not certain.
    LIKELY_CACHED = 'likely_cached',
    // Built here with none recorded, which does not mean it uses none.
    NOT_RECORDED = 'not_recorded',
}

export const CIRCULAR_BUFFER_ABSENCE_REASONS: Readonly<Record<CircularBufferAbsence, string>> = {
    [CircularBufferAbsence.NO_GRAPH]:
        'This report has no captured graph for this operation, so its circular buffers are unknown.',
    [CircularBufferAbsence.NOT_LAUNCHED]:
        'This operation ran no program on the device, so it has no circular buffers to show.',
    [CircularBufferAbsence.LAUNCH_FAILED]:
        "This operation's launch failed, and tt-metal recorded no circular buffers for it.",
    [CircularBufferAbsence.CACHED]:
        'This operation ran from the program cache, and tt-metal records circular buffers only when a program first runs.',
    [CircularBufferAbsence.LIKELY_CACHED]:
        'tt-metal recorded no circular buffers for this operation, most likely because it ran from the program cache.',
    [CircularBufferAbsence.NOT_RECORDED]:
        'tt-metal recorded no circular buffers for this operation, so how much it uses is unknown.',
};
