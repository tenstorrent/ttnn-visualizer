// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { BufferData, Node, NodeType } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';
import { buildBufferData, buildOperationDetails, createNodeFactory } from './helpers/operationDetailsFixtures';

// As on the vgg_unet demo: a 12 B page the snapshot records unpadded, reserved padded to the 16 B alignment. #2774
const ADDRESS = 1_400_000;
const UNPADDED = 12;
const PADDED = 16;

type BufferEventParams = Record<string, string>;

/** One operation's graph of L1 Small allocations and frees, each carrying `params` over the defaults. */
const createGraph = (
    events: { nodeType: NodeType; params?: BufferEventParams }[],
    bufferType: BufferType = BufferType.L1_SMALL,
) => {
    const mkNode = createNodeFactory();

    return [
        mkNode({ node_type: NodeType.function_start, params: { name: 'Op' } } as unknown as Partial<Node>),
        ...events.map(({ nodeType, params }) =>
            mkNode({
                node_type: nodeType,
                params: {
                    // tt-metal writes an L1 Small buffer's `type` as 'L1' and tells it apart only by `buffer_type`.
                    type: 'L1',
                    buffer_type: bufferType,
                    address: String(ADDRESS),
                    device_id: '0',
                    size: String(UNPADDED * 2),
                    num_cores: '2',
                    ...params,
                },
            } as unknown as Partial<Node>),
        ),
        mkNode({ node_type: NodeType.function_end, params: { name: 'Op' } } as unknown as Partial<Node>),
    ];
};

const allocation = (params: BufferEventParams = {}) => ({ nodeType: NodeType.buffer_allocate, params });
const free = () => ({ nodeType: NodeType.buffer_deallocate });

const snapshotRow = (bufferType: BufferType, size = UNPADDED, deviceId = 0): BufferData =>
    buildBufferData({ address: ADDRESS, buffer_type: bufferType, max_size_per_bank: size, device_id: deviceId });

/** Builds an operation the way the page does: `buffers` per device, `buffersSummary` collapsed by address. */
const buildDetails = (deviceOperations: Node[], buffers: BufferData[], buffersSummary: BufferData[] = buffers) =>
    buildOperationDetails({ data: { device_operations: deviceOperations, buffers, buffersSummary } });

const getPlotSizes = (deviceOperations: Node[], snapshot: BufferData[], bufferType = BufferType.L1_SMALL) =>
    buildDetails(deviceOperations, snapshot)
        .memoryData(bufferType)
        .memory.map((chunk) => chunk.size);

/** The size Device operations draws each L1 buffer event with, in graph order. */
const getDeviceOperationSizes = (details: ReturnType<typeof buildDetails>) =>
    details.deviceOperations.flatMap((op) => op.bufferList.map((buffer) => buffer.size));

describe('OperationDetails L1 Small plot sizes', () => {
    it('draws an L1 Small buffer at the padded size its node records, as Device operations does', () => {
        const details = buildDetails(createGraph([allocation({ max_size_per_bank: String(PADDED) })]), [
            snapshotRow(BufferType.L1_SMALL),
        ]);
        const { memory, condensed } = details.memoryData(BufferType.L1_SMALL);

        expect(memory.map((chunk) => chunk.size)).toEqual([PADDED]);
        expect(getDeviceOperationSizes(details)).toEqual([PADDED]);
        // The condensed range sets the plot's zoom and enables its switch.
        expect(condensed).toEqual(expect.objectContaining({ address: ADDRESS, size: PADDED }));
    });

    it('draws the allocation left live at a reused address, as Device operations does', () => {
        const details = buildDetails(
            createGraph([
                // The freed allocation is the larger, so "the largest ever allocated" can't pass for "the live one".
                allocation({ max_size_per_bank: '32' }),
                free(),
                allocation({ max_size_per_bank: String(PADDED) }),
            ]),
            [snapshotRow(BufferType.L1_SMALL)],
        );

        expect(details.memoryData(BufferType.L1_SMALL).memory.map((chunk) => chunk.size)).toEqual([PADDED]);
        expect(getDeviceOperationSizes(details).at(-1)).toEqual(PADDED);
    });

    it('draws the largest size an address records across devices, as the snapshot summary collapses them', () => {
        const graph = createGraph([
            // The larger comes first, so "the last device wins" can't pass for "the largest".
            allocation({ device_id: '0', max_size_per_bank: '32' }),
            allocation({ device_id: '1', max_size_per_bank: String(PADDED) }),
        ]);
        const buffers = [snapshotRow(BufferType.L1_SMALL, UNPADDED, 0), snapshotRow(BufferType.L1_SMALL, UNPADDED, 1)];
        const details = buildDetails(graph, buffers, [snapshotRow(BufferType.L1_SMALL)]);

        expect(details.memoryData(BufferType.L1_SMALL).memory.map((chunk) => chunk.size)).toEqual([32]);
    });

    it('keeps a device without a node at its own size, larger than another device records', () => {
        // Device 0's node records 16 B; device 1 allocated the address in an earlier operation, at 32 B.
        const graph = createGraph([allocation({ device_id: '0', max_size_per_bank: String(PADDED) })]);
        const buffers = [snapshotRow(BufferType.L1_SMALL, UNPADDED, 0), snapshotRow(BufferType.L1_SMALL, 32, 1)];
        const details = buildDetails(graph, buffers, [snapshotRow(BufferType.L1_SMALL, 32)]);

        expect(details.memoryData(BufferType.L1_SMALL).memory.map((chunk) => chunk.size)).toEqual([32]);
        expect(getDeviceOperationSizes(details)).toEqual([PADDED]);
    });

    it('aligns the snapshot size when the operation has no graph', () => {
        const details = buildOperationDetails({
            data: {
                device_operations: null as unknown as Node[],
                buffers: [snapshotRow(BufferType.L1_SMALL)],
                buffersSummary: [snapshotRow(BufferType.L1_SMALL)],
            },
        });

        expect(details.memoryData(BufferType.L1_SMALL).memory.map((chunk) => chunk.size)).toEqual([PADDED]);
    });

    // A buffer an earlier operation allocated has no node in this operation's graph.
    it.each([
        ['pads an unaligned', UNPADDED, PADDED],
        ['keeps an aligned', 32, 32],
    ])('%s snapshot size for an L1 Small buffer the graph records nothing for', (_label, snapshotSize, expected) => {
        expect(getPlotSizes([], [snapshotRow(BufferType.L1_SMALL, snapshotSize)])).toEqual([expected]);
    });

    it('aligns the snapshot size where the node records 0', () => {
        expect(
            getPlotSizes(createGraph([allocation({ max_size_per_bank: '0' })]), [snapshotRow(BufferType.L1_SMALL)]),
        ).toEqual([PADDED]);
    });

    it('aligns a size the node records unaligned, as older captures do, where Device operations does not', () => {
        const details = buildDetails(createGraph([allocation({ max_size_per_bank: String(UNPADDED) })]), [
            snapshotRow(BufferType.L1_SMALL),
        ]);

        expect(details.memoryData(BufferType.L1_SMALL).memory.map((chunk) => chunk.size)).toEqual([PADDED]);
        // Device operations draws what the node records; aligning it there is outside #2774.
        expect(getDeviceOperationSizes(details)).toEqual([UNPADDED]);
    });

    it('aligns a summary row the per-device snapshot lacks', () => {
        const graph = createGraph([allocation({ address: '999', max_size_per_bank: '64' })]);
        const details = buildDetails(graph, [], [snapshotRow(BufferType.L1_SMALL)]);

        expect(details.memoryData(BufferType.L1_SMALL).memory.map((chunk) => chunk.size)).toEqual([PADDED]);
    });

    it('leaves a buffer whose node and snapshot already agree as it was', () => {
        expect(
            getPlotSizes(createGraph([allocation({ max_size_per_bank: String(PADDED) })]), [
                snapshotRow(BufferType.L1_SMALL, PADDED),
            ]),
        ).toEqual([PADDED]);
    });

    it('keeps the snapshot size in the L1 plot, which this rule does not cover', () => {
        const graph = createGraph([allocation({ max_size_per_bank: String(PADDED) })], BufferType.L1);

        expect(getPlotSizes(graph, [snapshotRow(BufferType.L1)], BufferType.L1)).toEqual([UNPADDED]);
    });
});
