// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import {
    BufferData,
    type Node,
    type OperationDescription,
    type OperationDetailsData,
    type Tensor,
} from '../../src/model/APIData';
import { BufferType } from '../../src/model/BufferType';
import { TensorDeallocationReport } from '../../src/model/BufferSummary';
import { OperationDetails, OperationMemoryConfig } from '../../src/model/OperationDetails';

/**
 * Shared builders for `OperationDetails`, so specs don't each hand-roll the
 * minimal API shape the model needs. The L1 plot harness is in `renderL1Plots`.
 */
export const FIXTURE_L1_SIZE = 1_500_000;
// A Blackhole demo device's L1 bank count, which the fallback of 64 can't be mistaken for.
export const FIXTURE_L1_BANK_COUNT = 110;
// An interleaved L1 buffer that records no per-bank size or core count: 1 KiB on each of the fixture device's banks.
export const FIXTURE_INTERLEAVED_L1_PARAMS = { type: 'L1', size: String(1024 * FIXTURE_L1_BANK_COUNT), num_cores: '0' };

export const buildOperationDetailsData = (overrides: Partial<OperationDetailsData> = {}): OperationDetailsData =>
    ({
        id: 1,
        name: 'op',
        inputs: [],
        outputs: [],
        stack_trace: '',
        stack_trace_source_file_id: null,
        operationFileIdentifier: 'op',
        error: null,
        buffers: [],
        buffersSummary: [],
        l1_sizes: [FIXTURE_L1_SIZE],
        device_operations: [],
        ...overrides,
    }) as unknown as OperationDetailsData;

interface BuildOperationDetailsOptions {
    data?: Partial<OperationDetailsData>;
    deallocationReport?: TensorDeallocationReport[];
    // The report's operation list. The model walks it backwards from `data.id`
    // to name each buffer's tensor, so a spec that needs tensors resolved must
    // include the operation itself.
    operations?: OperationDescription[];
    memoryConfig?: Partial<OperationMemoryConfig>;
}

export const buildOperationDetails = ({
    data,
    deallocationReport = [],
    operations = [],
    memoryConfig = {},
}: BuildOperationDetailsOptions = {}): OperationDetails =>
    new OperationDetails(buildOperationDetailsData(data), operations, deallocationReport, {
        l1start: 0,
        l1end: FIXTURE_L1_SIZE,
        l1BankCount: null,
        ...memoryConfig,
    });

export const buildBufferData = (overrides: Partial<BufferData> = {}): BufferData => ({
    operation_id: 1,
    device_id: 0,
    address: 0,
    max_size_per_bank: 1024,
    buffer_type: BufferType.L1,
    ...overrides,
});

export const buildTensor = (overrides: Partial<Tensor> = {}): Tensor => ({
    id: 1,
    address: 0,
    buffer_type: BufferType.L1,
    producers: [],
    consumers: [],
    producerNames: [],
    consumerNames: [],
    shape: 'Shape([1, 32])',
    dtype: 'DataType.BFLOAT16',
    layout: 'Layout.TILE',
    memory_config: null,
    device_id: 0,
    comparison: null,
    io: null,
    size: null,
    ...overrides,
});

export const buildOperationDescription = (overrides: Partial<OperationDescription> = {}): OperationDescription =>
    ({
        id: 1,
        name: 'op',
        inputs: [],
        outputs: [],
        stack_trace: '',
        stack_trace_source_file_id: null,
        device_operations: [],
        operationFileIdentifier: 'op',
        error: null,
        duration: 0,
        arguments: [],
        processedConnections: [],
        deviceOperationNameList: [],
        ...overrides,
    }) as OperationDescription;

/**
 * Returns a node builder with its own id counter, so a spec gets ids unique
 * within the graph it builds without sharing or resetting a module counter.
 */
export const createNodeFactory = () => {
    let nextId = 0;

    return <T extends Partial<Node>>(node: T): Node => {
        nextId += 1;
        return { id: nextId, connections: [], inputs: [], outputs: [], ...node } as Node;
    };
};
