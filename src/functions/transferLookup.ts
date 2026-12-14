// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { NoCTransfer } from '../model/NPEModel';

export interface TransferLookup {
    transferById: ReadonlyMap<NoCTransfer['id'], NoCTransfer>;
    /** Each transfer's position in the trace, so a step's transfers can keep the trace's order. */
    transferIndexById: ReadonlyMap<NoCTransfer['id'], number>;
}

/**
 * @description Indexes a trace's transfers by id. A whole trace holds hundreds of thousands,
 * so finding each active transfer by a scan on every scrub cost tens of milliseconds (#2461).
 * The first transfer of a repeated id wins, as a scan would find it.
 */
export const getTransferLookup = (transfers: readonly NoCTransfer[]): TransferLookup => {
    const transferById = new Map<NoCTransfer['id'], NoCTransfer>();
    const transferIndexById = new Map<NoCTransfer['id'], number>();

    transfers.forEach((transfer, index) => {
        if (!transferById.has(transfer.id)) {
            transferById.set(transfer.id, transfer);
            transferIndexById.set(transfer.id, index);
        }
    });

    return { transferById, transferIndexById };
};

/**
 * @description The transfers of `activeIds`, once each and in the trace's order rather than
 * the step's, as a filter of the whole list returns them. Ids the trace lacks are skipped.
 */
export const getActiveTransfersInTraceOrder = (
    transfers: readonly NoCTransfer[],
    { transferIndexById }: TransferLookup,
    activeIds: readonly NoCTransfer['id'][],
): NoCTransfer[] => {
    const activeIndices = new Set<number>();

    for (const id of activeIds) {
        const index = transferIndexById.get(id);

        if (index !== undefined) {
            activeIndices.add(index);
        }
    }

    return [...activeIndices].sort((a, b) => a - b).map((index) => transfers[index]);
};
