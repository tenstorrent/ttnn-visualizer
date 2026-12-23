// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useCallback, useMemo } from 'react';
import { LinkUtilization, NPEData, NPE_LINK, NoCID, NoCTransfer, NoCType, SelectedNode } from '../../model/NPEModel';

interface UseShowActiveTransfersParams {
    npeData: NPEData;
    transferById: ReadonlyMap<NoCTransfer['id'], NoCTransfer>;
    selectedNode: SelectedNode | null;
    selectedTimestep: number;
    nocFilter: NoCType | null;
    onPause: () => void;
    hideAllTransfers: () => void;
    setSelectedNode: (value: SelectedNode | null) => void;
    setSelectedTransferList: (transfers: NoCTransfer[]) => void;
}

export const useShowActiveTransfers = ({
    npeData,
    transferById,
    selectedNode,
    selectedTimestep,
    nocFilter,
    onPause,
    hideAllTransfers,
    setSelectedNode,
    setSelectedTransferList,
}: UseShowActiveTransfersParams) => {
    return useCallback(
        (linkUtilizationData: LinkUtilization | null, index?: number) => {
            hideAllTransfers();
            if (linkUtilizationData === null || selectedNode?.index === index) {
                setSelectedNode(null);
                setSelectedTransferList([]);
                return;
            }

            if (index !== undefined) {
                setSelectedNode({
                    index,
                    coords: [
                        linkUtilizationData[NPE_LINK.CHIP_ID],
                        linkUtilizationData[NPE_LINK.Y],
                        linkUtilizationData[NPE_LINK.X],
                    ],
                });
            }

            onPause();

            const activeTransfers = npeData.timestep_data[selectedTimestep].active_transfers
                .map((transferId) => {
                    const transfer = transferById.get(transferId);

                    const routes = transfer?.route
                        ?.map((r) =>
                            r.links.some(
                                (link) =>
                                    link[NPE_LINK.Y] === linkUtilizationData[NPE_LINK.Y] &&
                                    link[NPE_LINK.X] === linkUtilizationData[NPE_LINK.X] &&
                                    link[NPE_LINK.CHIP_ID] === linkUtilizationData[NPE_LINK.CHIP_ID] &&
                                    (nocFilter === null || link[NPE_LINK.NOC_ID].indexOf(nocFilter) === 0),
                            )
                                ? r
                                : null,
                        )
                        .filter((r) => r !== null);

                    if (routes && routes.length > 0) {
                        return transfer;
                    }
                    return undefined;
                })
                .filter((tr): tr is NoCTransfer => tr !== undefined);

            setSelectedTransferList(activeTransfers);
        },
        [
            npeData,
            transferById,
            selectedTimestep,
            selectedNode,
            nocFilter,
            onPause,
            hideAllTransfers,
            setSelectedNode,
            setSelectedTransferList,
        ],
    );
};

const isIndexBelow = (value: unknown, size: number): value is number =>
    typeof value === 'number' && Number.isInteger(value) && value >= 0 && value < size;

/**
 * Whether a link's row and column are cells of a chip `rows` by `cols`.
 *
 * A trace is somebody else's file, and these coordinates index arrays: a row of `"__proto__"`
 * reaches `Array.prototype`, so writing through it would change every array in the tab, and a
 * row of a billion would size one for it.
 */
export const isLinkOnGrid = (link: readonly unknown[], rows: number, cols: number): boolean =>
    isIndexBelow(link[NPE_LINK.Y], rows) && isIndexBelow(link[NPE_LINK.X], cols);

export function useSelectedTransferGrouping(
    selectedTransferList: NoCTransfer[],
    selectedNode: { coords: number[] } | null,
    rows: number,
    cols: number,
) {
    const transferListSelectionRendering = useMemo(() => {
        const selectedNoCByDevice = new Map<number, Array<Array<Array<{ transfer: number; nocId: NoCID }>>>>();

        selectedTransferList.forEach((transfer) => {
            transfer.route.forEach((route) => {
                route.links.forEach((link) => {
                    if (!isLinkOnGrid(link, rows, cols)) {
                        return;
                    }
                    const [deviceId, row, col] = link;
                    const list = selectedNoCByDevice.get(deviceId) || [];

                    list[row] = list[row] || [];
                    list[row][col] = list[row][col] || [];
                    list[row][col].push({
                        transfer: transfer.id,
                        nocId: link[NPE_LINK.NOC_ID],
                    });

                    selectedNoCByDevice.set(deviceId, list);
                });
            });
        });

        return selectedNoCByDevice;
    }, [selectedTransferList, rows, cols]);

    const groupedTransfersByNoCID = useMemo<Record<NoCID, NoCTransfer[]>>(() => {
        if (!selectedNode?.coords) {
            return {} as Record<NoCID, NoCTransfer[]>;
        }

        const [targetDeviceID, targetRow, targetCol] = selectedNode.coords;
        // No prototype: the keys are a trace's NoC ids, and on a plain object one named
        // `constructor` or `__proto__` would find an inherited value instead of no group.
        const groups: Record<NoCID, NoCTransfer[]> = Object.create(null);

        selectedTransferList.forEach((transfer) => {
            transfer.route.forEach((route) => {
                route.links.forEach((link) => {
                    const [deviceId, row, col] = link;
                    if (deviceId === targetDeviceID && row === targetRow && col === targetCol) {
                        const nocId = link[NPE_LINK.NOC_ID];
                        if (!groups[nocId]) {
                            groups[nocId] = [];
                        }
                        if (!groups[nocId].some((t) => t.id === transfer.id)) {
                            groups[nocId].push(transfer);
                        }
                    }
                });
            });
        });

        return groups;
    }, [selectedTransferList, selectedNode]);

    return {
        transferListSelectionRendering,
        groupedTransfersByNoCID,
    };
}
