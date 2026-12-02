// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/** A graph node's address as a number, or null; some captures write null, which `Number` would read as 0. */
export const getGraphNodeAddress = (params: { address?: string | number | null } | null): number | null => {
    if (params?.address === undefined || params.address === null) {
        return null;
    }
    const address = Number(params.address);

    return Number.isFinite(address) ? address : null;
};

/** A `globally_allocated` CB is a kernel-side view onto an L1 tensor already counted as a buffer. #1651 */
export const isGloballyAllocatedCircularBuffer = (params: { globally_allocated?: unknown }): boolean =>
    Number(params.globally_allocated) === 1;
