// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import DeviceOperationArgument from '../src/components/operation-details/DeviceOperationArgument';
import { TEST_IDS } from '../src/definitions/TestIds';
import {
    INTERLEAVED_DRAM,
    MATMUL_PARAMS,
    MIXED_TENSOR_TUPLE,
    makeDeviceTensor,
} from './helpers/deviceOperationArguments';

afterEach(() => {
    cleanup();
});

describe('DeviceOperationArgument', () => {
    it('shows each tensor of a tuple as its own table of memory config rows', () => {
        render(<DeviceOperationArgument argument={MIXED_TENSOR_TUPLE} />);

        const [interleaved, sharded] = screen.getAllByTestId(TEST_IDS.DEVICE_OPERATION_ARGUMENT_TABLE);

        expect(within(interleaved).getByText('Tensor 1')).toBeInTheDocument();
        expect(within(interleaved).getByText('Storage')).toBeInTheDocument();
        expect(within(interleaved).getByText('Device')).toBeInTheDocument();
        expect(within(interleaved).getByText('INTERLEAVED')).toBeInTheDocument();
        expect(within(interleaved).getByText('DRAM')).toBeInTheDocument();
        expect(within(interleaved).queryByText('NdShardSpec')).not.toBeInTheDocument();

        expect(within(sharded).getByText('Tensor 2')).toBeInTheDocument();
        // `Shape` heads the tensor's own row and the shard spec's inner one.
        for (const header of ['Shape', 'DataType', 'MemoryLayout', 'BufferType', 'ShardSpec', 'NdShardSpec']) {
            expect(within(sharded).getAllByText(header).length).toBeGreaterThan(0);
        }
        expect(within(sharded).getByText('HEIGHT_SHARDED')).toBeInTheDocument();
        expect(within(sharded).getByText('L1')).toBeInTheDocument();
        expect(within(sharded).getByText('ROUND_ROBIN_1D')).toBeInTheDocument();
        expect(within(sharded).getAllByText('(0,0) – (3,0)')).toHaveLength(2);
    });

    it.each([
        ['L1_SMALL', 'L1 Small'],
        ['SYSTEM_MEMORY', 'System Memory'],
        ['FUTURE_BUFFER', 'FUTURE_BUFFER'],
    ])('shows buffer type %s as %s', (bufferType, label) => {
        render(
            <DeviceOperationArgument
                argument={INTERLEAVED_DRAM.replace('BufferType::DRAM', `BufferType::${bufferType}`)}
            />,
        );

        expect(screen.getByText(label)).toBeInTheDocument();
    });

    it('captions a tuple tensor by its place in the tuple', () => {
        render(<DeviceOperationArgument argument={`{std::nullopt, ${makeDeviceTensor(INTERLEAVED_DRAM)}}`} />);

        expect(screen.getByText('Tensor 2')).toBeInTheDocument();
        expect(screen.queryByText('Tensor 1')).not.toBeInTheDocument();
    });

    it("shows a params struct's memory config under its name", () => {
        render(<DeviceOperationArgument argument={MATMUL_PARAMS} />);

        expect(screen.getByRole('heading', { name: 'MatmulParams' })).toBeInTheDocument();
        expect(screen.getAllByTestId(TEST_IDS.DEVICE_OPERATION_ARGUMENT_TABLE)).toHaveLength(1);
    });

    it('keeps the raw text in a collapsed section', () => {
        const { container } = render(<DeviceOperationArgument argument={MATMUL_PARAMS} />);

        expect(screen.getByText('Raw')).toBeInTheDocument();
        expect(container.querySelector('code.arg')?.textContent).toContain('ComputeKernelConfig');
        expect(container.querySelector('.bp6-collapse-body')).toHaveAttribute('aria-hidden', 'true');
    });

    it('shows an argument it cannot parse as highlighted text and no table', () => {
        const { container } = render(<DeviceOperationArgument argument='<AllGatherAsyncParams>' />);

        expect(screen.queryByTestId(TEST_IDS.DEVICE_OPERATION_ARGUMENT_TABLE)).not.toBeInTheDocument();
        expect(screen.queryByText('Raw')).not.toBeInTheDocument();
        expect(container.querySelector('code.arg')?.textContent).toBe('<AllGatherAsyncParams>');
    });
});
