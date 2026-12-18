// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { BufferAllocateNode, BufferData, BufferDeallocateNode, Node, NodeType } from '../model/APIData';
import { StringBufferType, isL1BufferType } from '../model/BufferType';
import { BufferFootprint } from '../model/MemoryAllocations';
import { L1_NUM_CORES } from '../definitions/L1MemorySize';
import { normaliseDeviceId } from './cbDeviceSlots';
import { getGraphNodeAddress } from './graphNodeParams';

type BufferEventNode = BufferAllocateNode | BufferDeallocateNode;

// tt-metal writes an L1 Small buffer's `type` as 'L1' too.
const isL1BufferEventNode = (node: Node): node is BufferEventNode =>
    (node.node_type === NodeType.buffer_allocate || node.node_type === NodeType.buffer_deallocate) &&
    node.params?.type === StringBufferType.L1;

// An interleaved buffer records no core count: it spreads over every L1 bank.
const getEvenSplit = (
    { size, num_cores: numCores, type }: BufferEventNode['params'],
    l1BankCount: number,
): BufferFootprint => {
    const cores = parseInt(numCores, 10) || (type === StringBufferType.L1 ? l1BankCount : 1);

    return { perCoreSize: parseInt(size, 10) / cores, numCores: cores };
};

const getDeviceAddressKey = (deviceId: number | string | undefined, address: number): string =>
    `${normaliseDeviceId(deviceId) ?? ''}:${address}`;

/** The post-op snapshot's size for each allocation still live when the graph ends, by node id. */
const getSurvivingSizeByNodeId = (graph: readonly Node[], snapshot: readonly BufferData[]): Map<number, number> => {
    const snapshotSizeByKey = new Map<string, number>();

    snapshot.forEach((buffer) => {
        if (isL1BufferType(buffer.buffer_type)) {
            snapshotSizeByKey.set(getDeviceAddressKey(buffer.device_id, buffer.address), buffer.max_size_per_bank);
        }
    });

    const liveNodeIdByKey = new Map<string, number>();

    graph.forEach((node) => {
        const address = isL1BufferEventNode(node) ? getGraphNodeAddress(node.params) : null;

        if (address === null) {
            return;
        }

        const key = getDeviceAddressKey(node.params.device_id, address);

        if (node.node_type === NodeType.buffer_allocate) {
            liveNodeIdByKey.set(key, node.id);
        } else {
            liveNodeIdByKey.delete(key);
        }
    });

    const survivingSizeByNodeId = new Map<number, number>();

    liveNodeIdByKey.forEach((nodeId, key) => {
        const size = snapshotSizeByKey.get(key);

        if (size !== undefined) {
            survivingSizeByNodeId.set(nodeId, size);
        }
    });

    return survivingSizeByNodeId;
};

/**
 * Each L1 buffer node's footprint, by node id. Padded pages and uneven shards or banks put more than the even split on
 * a core, so a node takes its own `max_size_per_bank`, else the post-op snapshot's when the operation leaves it live.
 */
export const getL1BufferFootprints = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
    l1BankCount: number,
): Map<number, BufferFootprint> => {
    const survivingSizeByNodeId = getSurvivingSizeByNodeId(graph, snapshot);
    const footprintByNodeId = new Map<number, BufferFootprint>();

    graph.forEach((node) => {
        if (!isL1BufferEventNode(node)) {
            return;
        }

        const evenSplit = getEvenSplit(node.params, l1BankCount);
        const recorded = Number(node.params.max_size_per_bank ?? survivingSizeByNodeId.get(node.id));

        footprintByNodeId.set(node.id, Number.isFinite(recorded) ? { ...evenSplit, perCoreSize: recorded } : evenSplit);
    });

    return footprintByNodeId;
};

/** A buffer node's footprint as `getL1BufferFootprints` resolved it, or the even split for a node it does not hold. */
export const getBufferFootprint = (
    node: BufferEventNode,
    footprintByNodeId?: ReadonlyMap<number, BufferFootprint>,
): BufferFootprint => footprintByNodeId?.get(node.id) ?? getEvenSplit(node.params, L1_NUM_CORES);
