// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getDramFallbackSummary, getDramFallbacks } from '../src/functions/getDramFallbacks';
import { DRAM_FALLBACK_RETRY_WINDOW_OPERATIONS, DramFallbackSignal } from '../src/definitions/DramFallback';
import { AllocationFailureKind } from '../src/definitions/AllocationFailure';
import { AllocationFailure } from '../src/model/AllocationFailure';
import { OperationDescription } from '../src/model/APIData';
import { BufferType, StringBufferType } from '../src/model/BufferType';
import { makeAllocationFailure } from './helpers/allocationFailure';
import { makeMemoryConfigArgument, makeOperation, makeTensor } from './helpers/operationDescription';

const INPUT_ADDRESS = 7023392;
const OUTPUT_ADDRESS = 1048576;

const dramInput = makeTensor({ id: 10, address: INPUT_ADDRESS, buffer_type: BufferType.DRAM });
const dramOutput = makeTensor({ id: 11, address: OUTPUT_ADDRESS, buffer_type: BufferType.DRAM });
const l1Output = makeTensor({ id: 12, address: OUTPUT_ADDRESS, buffer_type: BufferType.L1 });

/** An op that asked for L1 and got DRAM, unless overridden. */
const requestingL1 = (overrides: Partial<OperationDescription> = {}): OperationDescription =>
    makeOperation({
        arguments: [makeMemoryConfigArgument(StringBufferType.L1)],
        inputs: [dramInput],
        outputs: [dramOutput],
        ...overrides,
    });

const NO_FAILURES = new Map<number, AllocationFailure>();

describe('getDramFallbacks — argument vs output', () => {
    it('flags an L1 request whose output it allocated in DRAM', () => {
        const fallbacks = getDramFallbacks([requestingL1({ id: 5 })], NO_FAILURES);

        expect(fallbacks.get(5)).toEqual({
            signal: DramFallbackSignal.ARGUMENT_MISMATCH,
            operationId: 5,
            requestedBufferType: BufferType.L1,
            dramOutputCount: 1,
            outputCount: 1,
        });
    });

    // Every DRAM output that asked for L1 in the reports measured for #2081 was this: a
    // ttnn.reshape taking the view path, its output at its DRAM input's address.
    it('ignores an output that aliases an input, as a reshape view does', () => {
        const view = requestingL1({
            name: 'ttnn.reshape',
            outputs: [makeTensor({ id: 11, address: INPUT_ADDRESS, buffer_type: BufferType.DRAM })],
        });

        expect(getDramFallbacks([view], NO_FAILURES).size).toBe(0);
    });

    // L1 and each device's DRAM are separate address spaces: an equal number there is no view.
    it.each([
        ['an L1 input', makeTensor({ id: 10, address: INPUT_ADDRESS, buffer_type: BufferType.L1 })],
        ['a DRAM input on another device', makeTensor({ ...dramInput, device_id: 1 })],
    ])('flags a DRAM output at the same address as %s', (_, input) => {
        const operation = requestingL1({
            inputs: [input],
            outputs: [makeTensor({ id: 11, address: INPUT_ADDRESS, buffer_type: BufferType.DRAM })],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(1);
    });

    // On older multi-device reports a mesh tensor's address is null and each device's is recorded apart.
    it('ignores a multi-device view whose per-device address matches its input', () => {
        const view = requestingL1({
            name: 'ttnn.squeeze',
            outputs: [
                makeTensor({
                    id: 11,
                    address: null,
                    device_id: null,
                    buffer_type: BufferType.DRAM,
                    device_addresses: [INPUT_ADDRESS, INPUT_ADDRESS],
                }),
            ],
        });

        expect(getDramFallbacks([view], NO_FAILURES).size).toBe(0);
    });

    // Newer multi-device reports set both: the scalar is one device's, the list has them all.
    it('compares every device in the address list, not only the scalar address', () => {
        const operation = requestingL1({
            inputs: [makeTensor({ ...dramInput, device_addresses: [INPUT_ADDRESS, INPUT_ADDRESS] })],
            outputs: [
                makeTensor({
                    id: 11,
                    address: INPUT_ADDRESS,
                    buffer_type: BufferType.DRAM,
                    device_addresses: [INPUT_ADDRESS, OUTPUT_ADDRESS],
                }),
            ],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(1);
    });

    it('flags a multi-device output that matches its input on only some devices', () => {
        const operation = requestingL1({
            inputs: [
                makeTensor({
                    ...dramInput,
                    address: null,
                    device_id: null,
                    device_addresses: [INPUT_ADDRESS, 2097152],
                }),
            ],
            outputs: [
                makeTensor({
                    id: 11,
                    address: null,
                    device_id: null,
                    buffer_type: BufferType.DRAM,
                    device_addresses: [INPUT_ADDRESS, OUTPUT_ADDRESS],
                }),
            ],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(1);
    });

    it('ignores a multi-device view when a device is missing from the input', () => {
        const operation = requestingL1({
            inputs: [makeTensor({ ...dramInput, address: null, device_id: null, device_addresses: [INPUT_ADDRESS] })],
            outputs: [
                makeTensor({
                    id: 11,
                    address: null,
                    device_id: null,
                    buffer_type: BufferType.DRAM,
                    device_addresses: [INPUT_ADDRESS, OUTPUT_ADDRESS],
                }),
            ],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(0);
    });

    // A conv2d with `deallocate_activation` frees its input, and a new buffer can land there.
    it('flags a DRAM output at its input address with a different element count', () => {
        const operation = requestingL1({
            outputs: [
                makeTensor({
                    id: 11,
                    address: INPUT_ADDRESS,
                    buffer_type: BufferType.DRAM,
                    shape: 'Shape([1, 1, 64, 64])',
                }),
            ],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(1);
    });

    // With either address unknown, aliasing can't be ruled out, so it is not flagged.
    it.each([
        ['the output', dramInput, makeTensor({ address: null, buffer_type: BufferType.DRAM })],
        ['the input', makeTensor({ ...dramInput, address: null }), dramOutput],
    ])('does not flag a DRAM output when the address of %s is unknown', (_, input, output) => {
        expect(getDramFallbacks([requestingL1({ inputs: [input], outputs: [output] })], NO_FAILURES).size).toBe(0);
    });

    // A view keeps its input's element count, so a mismatch rules one out before the address is read.
    it('flags a DRAM output with an unknown address and a different element count', () => {
        const operation = requestingL1({
            outputs: [makeTensor({ address: null, buffer_type: BufferType.DRAM, shape: 'Shape([1, 1, 64, 64])' })],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(1);
    });

    it('flags a DRAM output without an address when there is no DRAM input it could alias', () => {
        const operation = requestingL1({
            inputs: [],
            outputs: [makeTensor({ address: null, buffer_type: BufferType.DRAM })],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(1);
    });

    // A conv returns its prepared weights and bias too, always new DRAM buffers.
    it('does not flag a conv whose activation stayed in L1 beside DRAM weights and bias', () => {
        const conv = requestingL1({
            name: 'ttnn.conv2d',
            outputs: [l1Output, makeTensor({ id: 13, address: 2097152, buffer_type: BufferType.DRAM }), dramOutput],
        });

        expect(getDramFallbacks([conv], NO_FAILURES).size).toBe(0);
    });

    it('counts L1_SMALL as an L1 request', () => {
        const operation = requestingL1({ arguments: [makeMemoryConfigArgument(StringBufferType.L1_SMALL)] });

        expect(getDramFallbacks([operation], NO_FAILURES).get(1)).toMatchObject({
            requestedBufferType: BufferType.L1_SMALL,
        });
    });

    // The case the intermediate exclusion exists for: without it, this request reads as mixed.
    it('flags an L1 output request beside a DRAM intermediate', () => {
        const operation = requestingL1({
            arguments: [
                makeMemoryConfigArgument(StringBufferType.L1),
                makeMemoryConfigArgument(StringBufferType.DRAM, 'intermediate_memory_config'),
            ],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).get(1)).toMatchObject({
            signal: DramFallbackSignal.ARGUMENT_MISMATCH,
            requestedBufferType: BufferType.L1,
        });
    });

    it('reads a memory config passed positionally', () => {
        const operation = requestingL1({ arguments: [makeMemoryConfigArgument(StringBufferType.L1, '1')] });

        expect(getDramFallbacks([operation], NO_FAILURES).size).toBe(1);
    });

    it.each([
        ['an all-L1 output', { outputs: [l1Output] }],
        ['a DRAM request', { arguments: [makeMemoryConfigArgument(StringBufferType.DRAM)] }],
        [
            'a mixed L1 and DRAM request',
            {
                arguments: [
                    makeMemoryConfigArgument(StringBufferType.L1),
                    makeMemoryConfigArgument(StringBufferType.DRAM, 'memory_config_mm'),
                ],
            },
        ],
        ['no memory config argument', { arguments: [{ name: '1', value: '1, -1, 144', parsedValue: null }] }],
        [
            'an L1 intermediate and no output config',
            { arguments: [makeMemoryConfigArgument(StringBufferType.L1, 'intermediate_memory_config')] },
        ],
        // A config whose buffer type can't be read can't be shown to ask for L1.
        [
            'an L1 request beside one of an unknown buffer type',
            {
                arguments: [
                    makeMemoryConfigArgument(StringBufferType.L1),
                    makeMemoryConfigArgument('FUTURE_MEMORY', 'memory_config_mm'),
                ],
            },
        ],
        [
            'an L1 request beside one declaring no buffer type',
            {
                arguments: [
                    makeMemoryConfigArgument(StringBufferType.L1),
                    {
                        name: 'memory_config_mm',
                        value: 'MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,shard_spec=std::nullopt)',
                        parsedValue: null,
                    },
                ],
            },
        ],
    ])('does not flag %s', (_, overrides) => {
        expect(getDramFallbacks([requestingL1(overrides)], NO_FAILURES).size).toBe(0);
    });

    it('reports the first request when L1 and L1_SMALL are both asked for', () => {
        const operation = requestingL1({
            arguments: [
                makeMemoryConfigArgument(StringBufferType.L1_SMALL),
                makeMemoryConfigArgument(StringBufferType.L1, 'memory_config_mm'),
            ],
        });

        expect(getDramFallbacks([operation], NO_FAILURES).get(1)).toMatchObject({
            requestedBufferType: BufferType.L1_SMALL,
        });
    });

    // The tooltip reads "N of M outputs in DRAM", so the view counts in M only.
    it('counts only the DRAM outputs it allocated, beside a view of its input', () => {
        const view = makeTensor({ id: 13, address: INPUT_ADDRESS, buffer_type: BufferType.DRAM });
        const operation = requestingL1({ outputs: [dramOutput, view] });

        expect(getDramFallbacks([operation], NO_FAILURES).get(1)).toMatchObject({ dramOutputCount: 1, outputCount: 2 });
    });
});

describe('getDramFallbacks — retry after an L1 allocation failure', () => {
    const failed = makeOperation({ id: 10, name: 'ttnn.linear' });
    // The script asks for DRAM outright on its retry, so only the failure can tie the two together.
    const retry = (id: number) =>
        makeOperation({
            id,
            name: 'ttnn.linear',
            arguments: [makeMemoryConfigArgument(StringBufferType.DRAM)],
            outputs: [dramOutput],
        });
    const unrelated = (id: number) => makeOperation({ id, name: 'ttnn.add', outputs: [l1Output] });
    const failureByOpId = (failure: AllocationFailure = makeAllocationFailure({ operationId: 10 })) =>
        new Map([[10, failure]]);
    const belowLimit: AllocationFailure = {
        operationId: 10,
        operationName: 'ttnn.linear',
        kind: AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT,
        addressLimit: 1048576,
        allocatedAddress: 1015808,
    };

    it('flags the same-named op that ran next with a DRAM output', () => {
        const fallbacks = getDramFallbacks([failed, unrelated(11), retry(12)], failureByOpId());

        expect(fallbacks.get(12)).toEqual({
            signal: DramFallbackSignal.RETRY_AFTER_FAILURE,
            operationId: 12,
            failedOperationId: 10,
            failedOperationName: 'ttnn.linear',
            dramOutputCount: 1,
            outputCount: 1,
        });
    });

    /** A retry `offset` operations after the failure, with unrelated ops between. */
    const retryAt = (offset: number) => [
        failed,
        ...Array.from({ length: offset - 1 }, (_, index) => unrelated(11 + index)),
        retry(10 + offset),
    ];

    it('reaches the last operation in the retry window', () => {
        const offset = DRAM_FALLBACK_RETRY_WINDOW_OPERATIONS;

        expect(getDramFallbacks(retryAt(offset), failureByOpId()).get(10 + offset)?.signal).toBe(
            DramFallbackSignal.RETRY_AFTER_FAILURE,
        );
    });

    it('does not reach past the retry window', () => {
        expect(getDramFallbacks(retryAt(DRAM_FALLBACK_RETRY_WINDOW_OPERATIONS + 1), failureByOpId()).size).toBe(0);
    });

    // `null` is a buffer type the failure parser does not recognise: it can't be shown to be L1.
    it.each([StringBufferType.DRAM, null])('does not flag a retry after a %s bank failure', (bufferType) => {
        const failure = makeAllocationFailure({ operationId: 10, bufferType });

        expect(getDramFallbacks([failed, retry(11)], failureByOpId(failure)).size).toBe(0);
    });

    it.each<[string, AllocationFailure]>([
        ['an L1_SMALL bank failure', makeAllocationFailure({ operationId: 10, bufferType: StringBufferType.L1_SMALL })],
        [
            'an L1 bank failure after dependencies',
            makeAllocationFailure({
                operationId: 10,
                kind: AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES,
                allocatedBytes: 1300000,
                freeBytes: 82720,
                largestFreeBlockBytes: 65536,
            }),
        ],
        ['an interleaved L1 buffer below the address limit', belowLimit],
    ])('flags a retry after %s', (_, failure) => {
        expect(getDramFallbacks([failed, retry(11)], failureByOpId(failure)).has(11)).toBe(true);
    });

    // The L1 that ran out held something other than the output it asked to put in DRAM.
    it.each<[string, AllocationFailure]>([
        ['an L1 bank failure', makeAllocationFailure({ operationId: 10 })],
        ['an interleaved address-limit failure', belowLimit],
    ])('does not flag a retry after %s on an op that asked for DRAM', (_, failure) => {
        const failedRequestingDram = makeOperation({
            ...failed,
            arguments: [makeMemoryConfigArgument(StringBufferType.DRAM)],
        });

        expect(getDramFallbacks([failedRequestingDram, retry(11)], failureByOpId(failure)).size).toBe(0);
    });

    const circularBufferRange = { operationId: 10, operationName: 'ttnn.linear', coreRange: '[(x=0,y=0) - (x=7,y=7)]' };

    describe.each<[string, AllocationFailure]>([
        [
            'circular buffers outgrowing L1',
            {
                ...circularBufferRange,
                kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
                circularBufferRegionEnd: 1600000,
                maxL1Bytes: 1499136,
            },
        ],
        [
            'circular buffers clashing with an L1 buffer',
            {
                ...circularBufferRange,
                kind: AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
                circularBufferRegionEnd: 1100000,
                l1BufferAddress: 1048576,
            },
        ],
    ])('after %s', (_, failure) => {
        it('flags the retry of an op that asked for L1', () => {
            const failedRequestingL1 = makeOperation({
                ...failed,
                arguments: [makeMemoryConfigArgument(StringBufferType.L1)],
            });

            expect(getDramFallbacks([failedRequestingL1, retry(11)], failureByOpId(failure)).has(11)).toBe(true);
        });

        // Circular buffers are the program's, not the output's: a matmul's output defaults to DRAM.
        it('does not flag the retry of an op that did not ask for L1', () => {
            expect(getDramFallbacks([failed, retry(11)], failureByOpId(failure)).size).toBe(0);
        });
    });

    it('does not flag a retry that stayed in L1', () => {
        const stayedInL1 = makeOperation({ id: 11, name: 'ttnn.linear', outputs: [l1Output] });

        expect(getDramFallbacks([failed, stayedInL1], failureByOpId()).size).toBe(0);
    });

    // The first same-named op is the retry; once it stays in L1, a later DRAM call is a new one.
    it('looks only at the first same-named op in the window', () => {
        const stayedInL1 = makeOperation({ id: 11, name: 'ttnn.linear', outputs: [l1Output] });

        expect(getDramFallbacks([failed, stayedInL1, retry(12)], failureByOpId()).size).toBe(0);
    });

    // A conv retry prepares its weights and bias again, in DRAM, even when its activation fits.
    it('does not flag a conv retry whose activation stayed in L1', () => {
        const failedConv = makeOperation({ id: 10, name: 'ttnn.conv2d' });
        const convRetry = makeOperation({
            id: 11,
            name: 'ttnn.conv2d',
            outputs: [l1Output, makeTensor({ id: 13, address: 2097152, buffer_type: BufferType.DRAM }), dramOutput],
        });

        expect(getDramFallbacks([failedConv, convRetry], failureByOpId()).size).toBe(0);
    });

    it('does not flag a retry whose DRAM output is a view of its input', () => {
        const view = makeOperation({
            id: 11,
            name: 'ttnn.linear',
            inputs: [dramInput],
            outputs: [makeTensor({ id: 11, address: INPUT_ADDRESS, buffer_type: BufferType.DRAM })],
        });

        expect(getDramFallbacks([failed, view], failureByOpId()).size).toBe(0);
    });

    it('flags nothing when the failed op is the last one recorded', () => {
        expect(getDramFallbacks([unrelated(9), failed], failureByOpId()).size).toBe(0);
    });

    it('credits a retry to the nearest failure before it', () => {
        const earlierFailure = makeOperation({ id: 9, name: 'ttnn.linear' });
        const failureByOpIdForBoth = new Map([
            [9, makeAllocationFailure({ operationId: 9 })],
            [10, makeAllocationFailure({ operationId: 10 })],
        ]);

        expect(getDramFallbacks([earlierFailure, failed, retry(11)], failureByOpIdForBoth).get(11)).toMatchObject({
            failedOperationId: 10,
        });
    });

    it('outranks an argument mismatch on the same op', () => {
        const retryRequestingL1 = requestingL1({ id: 11, name: 'ttnn.linear' });

        expect(getDramFallbacks([failed, retryRequestingL1], failureByOpId()).get(11)?.signal).toBe(
            DramFallbackSignal.RETRY_AFTER_FAILURE,
        );
    });
});

describe('getDramFallbacks — implicit request (#2096)', () => {
    const l1Input = makeTensor({ id: 10, address: INPUT_ADDRESS, buffer_type: BufferType.L1 });

    /** A `ttnn.split` given no memory config, an L1 input and a DRAM output, unless overridden. */
    const implicitSplit = (overrides: Partial<OperationDescription> = {}): OperationDescription =>
        makeOperation({ id: 5, name: 'ttnn.split', inputs: [l1Input], outputs: [dramOutput], ...overrides });

    it('flags a split that should have followed its L1 input', () => {
        expect(getDramFallbacks([implicitSplit()], NO_FAILURES).get(5)).toEqual({
            signal: DramFallbackSignal.IMPLICIT_REQUEST,
            operationId: 5,
            dramOutputCount: 1,
            outputCount: 1,
        });
    });

    it('counts an L1_SMALL input as L1', () => {
        const input = makeTensor({ ...l1Input, buffer_type: BufferType.L1_SMALL });

        expect(getDramFallbacks([implicitSplit({ inputs: [input] })], NO_FAILURES).size).toBe(1);
    });

    // An L1 intermediate config says nothing about the output, so it leaves the request implicit.
    it('ignores an intermediate memory config', () => {
        const argument = { ...makeMemoryConfigArgument(StringBufferType.L1), name: 'intermediate_memory_config' };

        expect(getDramFallbacks([implicitSplit({ arguments: [argument] })], NO_FAILURES).get(5)?.signal).toBe(
            DramFallbackSignal.IMPLICIT_REQUEST,
        );
    });

    it.each([
        ['a DRAM input', { inputs: [dramInput] }],
        ['no input', { inputs: [] }],
        ['an output kept in L1', { outputs: [dramOutput, l1Output] }],
        ['a DRAM memory config', { arguments: [makeMemoryConfigArgument(StringBufferType.DRAM)] }],
        // conv2d and concat default to DRAM: the ops #2096 measured a general rule misfiring on.
        ['an op whose default output is DRAM', { name: 'ttnn.conv2d' }],
        ['ttnn.concat', { name: 'ttnn.concat' }],
    ])('ignores a split-like op with %s', (_, overrides) => {
        expect(getDramFallbacks([implicitSplit(overrides)], NO_FAILURES).size).toBe(0);
    });

    it('leaves an explicit L1 request to the argument mismatch', () => {
        const explicit = implicitSplit({ arguments: [makeMemoryConfigArgument(StringBufferType.L1)] });

        expect(getDramFallbacks([explicit], NO_FAILURES).get(5)?.signal).toBe(DramFallbackSignal.ARGUMENT_MISMATCH);
    });

    it('is outranked by a retry after an L1 failure', () => {
        const fallbacks = getDramFallbacks(
            [implicitSplit({ id: 4, outputs: [] }), implicitSplit()],
            new Map([[4, makeAllocationFailure({ operationId: 4 })]]),
        );

        expect(fallbacks.get(5)?.signal).toBe(DramFallbackSignal.RETRY_AFTER_FAILURE);
    });
});

describe('getDramFallbackSummary', () => {
    it('states the request against the outputs', () => {
        const view = makeTensor({ id: 13, address: INPUT_ADDRESS, buffer_type: BufferType.DRAM });
        const [fallback] = getDramFallbacks([requestingL1({ outputs: [dramOutput, view] })], NO_FAILURES).values();

        expect(getDramFallbackSummary(fallback)).toBe('Requested L1; 1 of 2 outputs in DRAM.');
    });

    it('names the operation that failed', () => {
        const fallbacks = getDramFallbacks(
            [
                makeOperation({ id: 412, name: 'ttnn.linear' }),
                makeOperation({ id: 413, name: 'ttnn.linear', outputs: [dramOutput] }),
            ],
            new Map([[412, makeAllocationFailure({ operationId: 412 })]]),
        );

        expect(getDramFallbackSummary(fallbacks.get(413)!)).toBe(
            'Retries operation 412 (ttnn.linear), which failed to allocate L1; 1 of 1 outputs in DRAM.',
        );
    });

    it('says the output should have followed its L1 input', () => {
        const split = makeOperation({
            name: 'ttnn.split',
            inputs: [makeTensor({ id: 10, address: INPUT_ADDRESS, buffer_type: BufferType.L1 })],
            outputs: [dramOutput],
        });
        const [fallback] = getDramFallbacks([split], NO_FAILURES).values();

        expect(getDramFallbackSummary(fallback)).toBe(
            'No memory config given, so the output should have followed its L1 input; 1 of 1 outputs in DRAM.',
        );
    });
});
