// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { NoCTransfer } from '../model/NPEModel';

export interface TransferLookup {
    /** The first transfer of each id, as a scan for it would find. */
    transferById: ReadonlyMap<NoCTransfer['id'], NoCTransfer>;
    /** Each id's first position in the trace, so a step's transfers can keep the trace's order. */
    transferIndexById: ReadonlyMap<NoCTransfer['id'], number>;
    /** The later positions of an id the trace repeats; most traces repeat none, so most ids have no entry. */
    repeatIndicesById: ReadonlyMap<NoCTransfer['id'], readonly number[]>;
}

/**
 * @description Indexes a trace's transfers by id. A whole trace holds hundreds of thousands,
 * so finding each active transfer by a scan on every scrub cost tens of milliseconds (#2461).
 * The first transfer of a repeated id wins a lookup by id, as a scan would find it; every
 * position is kept, so the active list still holds them all.
 */
export const getTransferLookup = (transfers: readonly NoCTransfer[]): TransferLookup => {
    const transferById = new Map<NoCTransfer['id'], NoCTransfer>();
    const transferIndexById = new Map<NoCTransfer['id'], number>();
    const repeatIndicesById = new Map<NoCTransfer['id'], number[]>();

    transfers.forEach((transfer, index) => {
        if (!transferById.has(transfer.id)) {
            transferById.set(transfer.id, transfer);
            transferIndexById.set(transfer.id, index);
            return;
        }

        const repeats = repeatIndicesById.get(transfer.id);

        if (repeats) {
            repeats.push(index);
        } else {
            repeatIndicesById.set(transfer.id, [index]);
        }
    });

    return { transferById, transferIndexById, repeatIndicesById };
};

/**
 * @description The transfers of `activeIds` in the trace's order rather than the step's, as a
 * filter of the whole list returns them: once each, and every transfer of an id the trace
 * repeats. Ids the trace lacks are skipped.
 */
export const getActiveTransfersInTraceOrder = (
    transfers: readonly NoCTransfer[],
    { transferIndexById, repeatIndicesById }: TransferLookup,
    activeIds: readonly NoCTransfer['id'][],
): NoCTransfer[] => {
    const activeIndices = new Set<number>();

    for (const id of activeIds) {
        const index = transferIndexById.get(id);

        if (index !== undefined) {
            activeIndices.add(index);
            repeatIndicesById.get(id)?.forEach((repeat) => activeIndices.add(repeat));
        }
    }

    return [...activeIndices].sort((a, b) => a - b).map((index) => transfers[index]);
};
