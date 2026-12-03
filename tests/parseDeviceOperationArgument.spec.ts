// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { DeviceArgumentKind, parseDeviceOperationArgument } from '../src/functions/parseDeviceOperationArgument';
import {
    HEIGHT_SHARDED_L1,
    INTERLEAVED_DRAM,
    MATMUL_PARAMS,
    MIXED_TENSOR_TUPLE,
    UNPARSED_ARGUMENTS,
    makeDeviceTensor,
} from './helpers/deviceOperationArguments';

describe('parseDeviceOperationArgument', () => {
    it("reads a params struct's output memory config", () => {
        const parsed = parseDeviceOperationArgument(MATMUL_PARAMS);

        expect(parsed.kind).toBe(DeviceArgumentKind.PARAMS);
        expect(parsed.label).toBe('MatmulParams');
        expect(parsed.memoryConfigs).toEqual([
            { memory_layout: 'TensorMemoryLayout::INTERLEAVED', buffer_type: 'L1', shard_spec: 'std::nullopt' },
        ]);
    });

    it('gives each tensor of a tuple its own memory config', () => {
        const parsed = parseDeviceOperationArgument(MIXED_TENSOR_TUPLE);

        expect(parsed.kind).toBe(DeviceArgumentKind.TENSORS);
        expect(parsed.tensors).toHaveLength(2);
        expect(parsed.tensors[0]).toMatchObject({ shape: '[3200, 1792]', dtype: 'BFLOAT16' });
        expect(parsed.tensors[0].memoryConfig?.shard_spec).toBe('std::nullopt');
        expect(parsed.tensors[1].memoryConfig).toMatchObject({
            memory_layout: 'TensorMemoryLayout::HEIGHT_SHARDED',
            shard_spec: { grid: '(0,0) – (3,0)' },
        });
    });

    it('reads a bare tensor', () => {
        const parsed = parseDeviceOperationArgument(makeDeviceTensor(HEIGHT_SHARDED_L1));

        expect(parsed.kind).toBe(DeviceArgumentKind.TENSORS);
        expect(parsed.tensors[0]).toMatchObject({ shape: '[1, 1, 128, 32]', dtype: 'BFLOAT16' });
    });

    it('reads a bare memory config', () => {
        const parsed = parseDeviceOperationArgument(INTERLEAVED_DRAM);

        expect(parsed.kind).toBe(DeviceArgumentKind.PARAMS);
        expect(parsed.label).toBeNull();
        expect(parsed.memoryConfigs).toHaveLength(1);
    });

    it('keeps the shape and dtype of a tensor whose memory config is cut off', () => {
        const tensor = makeDeviceTensor(INTERLEAVED_DRAM);
        const truncated = tensor.slice(0, tensor.indexOf('nd_shard_spec'));
        const parsed = parseDeviceOperationArgument(truncated);

        expect(parsed.kind).toBe(DeviceArgumentKind.TENSORS);
        expect(parsed.tensors[0]).toEqual({
            position: 1,
            storage: 'Device',
            shape: '[1, 1, 128, 32]',
            dtype: 'BFLOAT16',
            memoryConfig: null,
        });
    });

    it('numbers the tensors of a tuple by their place in it, past what is not a tensor', () => {
        const parsed = parseDeviceOperationArgument(
            `{${makeDeviceTensor(INTERLEAVED_DRAM)}, std::nullopt, ${makeDeviceTensor(HEIGHT_SHARDED_L1)}}`,
        );

        expect(parsed.tensors.map(({ position }) => position)).toEqual([1, 3]);
    });

    it("reads a tensor's storage", () => {
        const parsed = parseDeviceOperationArgument(
            makeDeviceTensor(INTERLEAVED_DRAM, undefined, undefined, 'HostStorage()'),
        );

        expect(parsed.tensors[0].storage).toBe('Host');
    });

    it('leaves a tuple unparsed when none of its tensors gives a shape, dtype or memory config', () => {
        expect(parseDeviceOperationArgument('{Tensor(storage=DeviceStorage()), Tensor(<opaque>)}').kind).toBe(
            DeviceArgumentKind.UNPARSED,
        );
    });

    it.each([
        ...UNPARSED_ARGUMENTS,
        ['a tuple of something other than tensors', '{<GlobalSemaphore>, <GlobalSemaphore>}'],
    ])('leaves %s unparsed', (_label, argument) => {
        expect(parseDeviceOperationArgument(argument).kind).toBe(DeviceArgumentKind.UNPARSED);
    });
});
