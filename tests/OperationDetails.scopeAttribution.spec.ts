// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { Node, NodeType } from '../src/model/APIData';
import { OperationDetails } from '../src/model/OperationDetails';
import { L1_NUM_CORES } from '../src/definitions/L1MemorySize';
import {
    FIXTURE_L1_BANK_COUNT,
    FIXTURE_L1_SIZE,
    buildBufferData,
    buildOperationDetails,
    buildOperationDetailsData,
    createNodeFactory,
} from './helpers/operationDetailsFixtures';

// The constructor's attribution and the modal's sort close scopes where
// `getScopeOutcomes` closes them, not on every `function_end`. #2099

const CORE = '{[(x=0,y=0) - (x=0,y=0)]}';

const createGraphBuilders = () => {
    const mkNode = createNodeFactory();

    return {
        start: (name: string) =>
            mkNode({ node_type: NodeType.function_start, params: { name } } as unknown as Partial<Node>),
        end: (name: string, params: { aborted?: string } = {}) =>
            mkNode({ node_type: NodeType.function_end, params: { name, ...params } } as unknown as Partial<Node>),
        cb: (size: number) =>
            mkNode({
                node_type: NodeType.circular_buffer_allocate,
                params: {
                    address: String(1000 + size),
                    size: String(size),
                    core_range_set: CORE,
                    globally_allocated: '0',
                },
            } as unknown as Partial<Node>),
        freeAll: () =>
            mkNode({ node_type: NodeType.circular_buffer_deallocate_all, params: {} } as unknown as Partial<Node>),
        tensor: () =>
            mkNode({
                node_type: NodeType.buffer_allocate,
                params: { address: '900', type: 'L1', size: '65536', num_cores: '64' },
            } as unknown as Partial<Node>),
        // 1 KiB on each of the fixture device's L1 banks.
        interleavedBuffer: () =>
            mkNode({
                node_type: NodeType.buffer_allocate,
                params: { address: '900', type: 'L1', size: String(1024 * FIXTURE_L1_BANK_COUNT), num_cores: '0' },
            } as unknown as Partial<Node>),
        shardedBuffer: (params: Record<string, string> = {}) =>
            mkNode({
                node_type: NodeType.buffer_allocate,
                params: { address: '900', type: 'L1', size: '4096', num_cores: '2', ...params },
            } as unknown as Partial<Node>),
        tensorRecord: (tensorId: number) =>
            mkNode({
                node_type: NodeType.tensor,
                params: { shape: '[1, 32]', tensor_id: tensorId },
            } as unknown as Partial<Node>),
    };
};

/** Each device operation's name with the sizes of the CBs attributed to it. */
const cbSizesByDeviceOperation = (deviceOperations: Node[]) =>
    buildOperationDetails({ data: { device_operations: deviceOperations } }).deviceOperations.map((op) => [
        op.name,
        op.cbList.map((cb) => cb.size),
    ]);

describe('OperationDetails device operation attribution', () => {
    it('attributes nothing to a scope its enclosing end closed', () => {
        const { start, end, cb } = createGraphBuilders();

        expect(
            cbSizesByDeviceOperation([start('ttnn.conv2d'), start('Conv2d'), cb(4096), end('ttnn.conv2d'), cb(2048)]),
        ).toEqual([
            ['ttnn.conv2d', []],
            ['Conv2d', [4096]],
        ]);
    });

    it('keeps attributing to the open scope past a stray end', () => {
        const { start, end, cb } = createGraphBuilders();

        expect(
            cbSizesByDeviceOperation([
                start('Conv2d'),
                end('ttnn.matmul', { aborted: 'true' }),
                cb(2048),
                end('Conv2d'),
            ]),
        ).toEqual([['Conv2d', [2048]]]);
    });

    it('attributes nothing after crossed ends close both scopes', () => {
        const { start, end, cb } = createGraphBuilders();

        expect(cbSizesByDeviceOperation([start('A'), start('B'), end('A'), cb(2048), end('B')])).toEqual([
            ['A', []],
            ['B', []],
        ]);
    });

    it('tells a scope from one of the same name inside it', () => {
        const { start, end, cb } = createGraphBuilders();

        expect(
            cbSizesByDeviceOperation([start('Conv'), start('Conv'), cb(1024), end('Conv'), cb(2048), end('Conv')]),
        ).toEqual([
            ['Conv', [2048]],
            ['Conv', [1024]],
        ]);
    });

    it('gives a scope its own L1 buffers and tensor, not those of one of the same name inside it', () => {
        const { start, end, cb, tensor, tensorRecord } = createGraphBuilders();
        const { deviceOperations } = buildOperationDetails({
            data: {
                device_operations: [
                    start('Conv'),
                    start('Conv'),
                    cb(1024),
                    end('Conv'),
                    tensor(),
                    tensorRecord(7),
                    end('Conv'),
                ],
            },
        });

        expect(deviceOperations.map((op) => [op.bufferList.map((buffer) => buffer.size), op.tensor?.id])).toEqual([
            [[1024], 7],
            [[], undefined],
        ]);
    });
});

describe('OperationDetails device operation L1 buffer sizes', () => {
    // 4 KiB over two cores splits evenly into 2 KiB a core, where a padded page records 3 KiB.
    it.each([
        ['the node records', { max_size_per_bank: '3072' }, []],
        ['the post-op snapshot records', {}, [buildBufferData({ address: 900, max_size_per_bank: 3072 })]],
    ])('sizes a sharded L1 buffer at the per-core size %s', (_label, params, buffers) => {
        const { start, end, shardedBuffer } = createGraphBuilders();
        const { deviceOperations } = buildOperationDetails({
            data: { device_operations: [start('Op'), shardedBuffer(params), end('Op')], buffers },
        });

        expect(deviceOperations[0].bufferList.map((buffer) => buffer.size)).toEqual([3072]);
    });

    it.each([
        ['the bank count it is given', { l1BankCount: FIXTURE_L1_BANK_COUNT }, 1024],
        ['L1_NUM_CORES without one', { l1BankCount: null }, (1024 * FIXTURE_L1_BANK_COUNT) / L1_NUM_CORES],
    ])('splits an interleaved L1 buffer that records no size over %s', (_label, memoryConfig, expected) => {
        const { start, end, interleavedBuffer } = createGraphBuilders();
        const { deviceOperations } = new OperationDetails(
            buildOperationDetailsData({ device_operations: [start('Op'), interleavedBuffer(), end('Op')] }),
            [],
            [],
            { l1start: 0, l1end: FIXTURE_L1_SIZE, ...memoryConfig },
        );

        expect(deviceOperations[0].bufferList.map((buffer) => buffer.size)).toEqual([expected]);
    });

    it('draws an interleaved L1 buffer in the L1 plot at the size it resolves to', () => {
        const { start, end, interleavedBuffer } = createGraphBuilders();
        const details = new OperationDetails(
            buildOperationDetailsData({ device_operations: [start('Op'), interleavedBuffer(), end('Op')] }),
            [],
            [],
            { l1start: 0, l1end: FIXTURE_L1_SIZE, l1BankCount: FIXTURE_L1_BANK_COUNT },
        );
        const { bufferMemory, bufferChartDataByOperation } = details.memoryData();

        expect(bufferMemory).toContainEqual(expect.objectContaining({ address: 900, size: 1024 }));
        expect([...bufferChartDataByOperation.values()].flat().map((trace) => trace.width)).toEqual([[1024]]);
    });
});

describe('OperationDetails.sortDeviceOperationsByBufferDeallocation scope closes', () => {
    const sort = (nodes: Node[]) =>
        OperationDetails.prototype.sortDeviceOperationsByBufferDeallocation(nodes).map((node) => nodes.indexOf(node));

    it('keeps a free-all with its scope past a stray end', () => {
        const { start, end, cb, freeAll, tensor } = createGraphBuilders();
        const nodes = [
            start('Conv2d'),
            freeAll(),
            end('ttnn.matmul', { aborted: 'true' }),
            cb(4096),
            tensor(),
            end('Conv2d'),
        ];

        // The free-all moves after the scope's buffers rather than being dropped.
        expect(sort(nodes)).toEqual([0, 2, 3, 1, 4, 5]);
    });

    it('does not carry a scope left open into the second pass', () => {
        const { start, cb, freeAll, tensor } = createGraphBuilders();
        const nodes = [freeAll(), cb(1024), tensor(), start('Matmul'), cb(4096)];

        // A buffer before any scope keys the free-all outside every scope, which it is.
        expect(sort(nodes)).toEqual([1, 0, 2, 3, 4]);
    });
});
