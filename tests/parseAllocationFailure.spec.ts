// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it, vi } from 'vitest';
import {
    getAllocationFailureDetail,
    getAllocationFailureDiagnosis,
    getAllocationFailureSummary,
    parseAllocationFailure,
} from '../src/functions/parseAllocationFailure';
import {
    ALLOCATION_FAILURE_REASON_LABELS,
    AllocationFailureKind,
    AllocationFailureReason,
} from '../src/definitions/AllocationFailure';
import { Node, NodeType, Operation } from '../src/model/APIData';
import { StringBufferType } from '../src/model/BufferType';
import { BankAllocationFailure } from '../src/model/AllocationFailure';
import { makeAllocationFailure } from './helpers/allocationFailure';

const BACKTRACE = 'backtrace:\n --- /workspace/build_Release/lib/libtt_metal.so(+0x570add) [0x7f0bc96eeadd]\n';

// As stored in a local report: the older allocator stops at the bank size.
const LEGACY_OUT_OF_MEMORY = `TT_FATAL @ /workspace/tt_metal/impl/allocator/bank_manager.cpp:433: address.has_value()
info:
Out of Memory: Not enough space to allocate 3276800 B L1 buffer across 4 banks, where each bank needs to store 819200 B, but bank size is only 1382720 B
${BACKTRACE}`;

// `bank_manager.cpp` at tt-metal e26c5edc51f.
const OUT_OF_MEMORY = `TT_FATAL @ /workspace/tt_metal/impl/allocator/bank_manager.cpp:486: false
info:
Out of Memory: Not enough space to allocate 3276800 B L1 buffer across 4 banks, where each bank needs to store 819200 B, but bank size is 1382720 B (allocated: 1000000 B, free: 382720 B, largest free block: 300000 B)
${BACKTRACE}`;

// A 3 KiB block holds the request, but a 1 KiB dependency range splits it into two windows.
const OUT_OF_MEMORY_WITH_DEPENDENCIES =
    'Out of Memory: Not enough space after considering dependencies to allocate 4096 B DRAM across 2 banks (2048 B per bank), bank size is 8192 B (allocated: 3072 B, free: 5120 B, largest free block: 3072 B). After subtracting 1 dependency range(s) and 0 additional occupied range(s), 2048 B remained placeable across 2 window(s), largest 1024 B';

// The allocator is itself fragmented: no block holds the request, so none is placeable.
const OUT_OF_MEMORY_WITH_DEPENDENCIES_FRAGMENTED =
    'Out of Memory: Not enough space after considering dependencies to allocate 1638400 B DRAM across 2 banks (819200 B per bank), bank size is 1382720 B (allocated: 382720 B, free: 1000000 B, largest free block: 300000 B). After subtracting 1 dependency range(s) and 0 additional occupied range(s), 0 B remained placeable across 0 window(s), largest 0 B';

// Before tt-metal 60e6701fa4e: no placeable figures after the allocator statistics.
const OUT_OF_MEMORY_WITH_DEPENDENCIES_WITHOUT_PLACEABLE = OUT_OF_MEMORY_WITH_DEPENDENCIES.replace(
    /\. After subtracting.*$/,
    '',
);

// `free_list_opt.cpp`'s format string, unchanged at tt-metal 1ea57244bac: a TT_THROW, not a TT_FATAL.
// Only reports from tt-metal between its #30386 (the errors table) and #31987 carry it: since
// #31987 the limit equals the L1 allocator's offset, so no address falls below it.
const BELOW_INTERLEAVED_ADDRESS_LIMIT = `TT_THROW @ /workspace/tt_metal/impl/allocator/algorithms/free_list_opt.cpp:96: tt::exception
info:
Out of Memory: Cannot allocate at an address below 1048576. Allocation at 1015808
${BACKTRACE}`;

// As stored in a local report.
const CIRCULAR_BUFFERS_CLASH = `TT_THROW @ /workspace/tt_metal/impl/program/program.cpp:921: tt::exception
info:
Statically allocated circular buffers in program 166 clash with L1 buffers on core range [(x=0,y=0) - (x=4,y=7)]. L1 buffer allocated at 600256 and static circular buffer region ends at 621824
${BACKTRACE}`;

const BEYOND_L1_HEAD = 'Statically allocated circular buffers on core range ';
const BEYOND_L1_TAIL = ' grow to 1600000 B which is beyond max L1 size of 1499136 B';
const CLASH_HEAD = 'Statically allocated circular buffers in program 166 clash with L1 buffers on core range ';
const CLASH_TAIL = '. L1 buffer allocated at 600256 and static circular buffer region ends at 621824';
const CORE_RANGE = '[(x=0,y=0) - (x=7,y=7)]';

const CIRCULAR_BUFFERS_BEYOND_L1_MESSAGE = `${BEYOND_L1_HEAD}${CORE_RANGE}${BEYOND_L1_TAIL}`;
const CIRCULAR_BUFFERS_CLASH_MESSAGE = `${CLASH_HEAD}${CORE_RANGE}${CLASH_TAIL}`;

// The error as the API nests it under its operation, without the operation's id or name.
const operationError = (message: string, errorType = 'RuntimeError'): Pick<Operation, 'id' | 'name' | 'error'> => ({
    id: 240,
    name: 'ttnn.conv2d',
    error: {
        error_type: errorType,
        error_message: message,
        stack_trace: '',
        timestamp: '',
        rank: 0,
    },
});

describe('parseAllocationFailure', () => {
    it('reads an out-of-memory error from older tt-metal, which reports no free space', () => {
        expect(parseAllocationFailure(operationError(LEGACY_OUT_OF_MEMORY))).toMatchObject({
            operationId: 240,
            operationName: 'ttnn.conv2d',
            kind: AllocationFailureKind.BANK_OUT_OF_MEMORY,
            bufferType: StringBufferType.L1,
            requestedBytes: 3276800,
            numBanks: 4,
            bytesPerBank: 819200,
            bankSizeBytes: 1382720,
            freeBytes: null,
            largestFreeBlockBytes: null,
        });
    });

    it('reads the allocator statistics newer tt-metal appends', () => {
        expect(parseAllocationFailure(operationError(OUT_OF_MEMORY))).toMatchObject({
            kind: AllocationFailureKind.BANK_OUT_OF_MEMORY,
            allocatedBytes: 1000000,
            freeBytes: 382720,
            largestFreeBlockBytes: 300000,
        });
    });

    it('reads the dependency-aware out-of-memory error', () => {
        expect(parseAllocationFailure(operationError(OUT_OF_MEMORY_WITH_DEPENDENCIES))).toMatchObject({
            kind: AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES,
            bufferType: StringBufferType.DRAM,
            requestedBytes: 4096,
            numBanks: 2,
            bytesPerBank: 2048,
            freeBytes: 5120,
            largestFreeBlockBytes: 3072,
            placeableBytes: 2048,
            largestPlaceableBytes: 1024,
        });
    });

    it('reads the dependency-aware error from before it reported what was placeable', () => {
        expect(parseAllocationFailure(operationError(OUT_OF_MEMORY_WITH_DEPENDENCIES_WITHOUT_PLACEABLE))).toMatchObject(
            {
                kind: AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES,
                freeBytes: 5120,
                placeableBytes: null,
                largestPlaceableBytes: null,
            },
        );
    });

    it('leaves the placeable figures empty on the plain out-of-memory error', () => {
        expect(parseAllocationFailure(operationError(OUT_OF_MEMORY))).toMatchObject({
            kind: AllocationFailureKind.BANK_OUT_OF_MEMORY,
            placeableBytes: null,
            largestPlaceableBytes: null,
        });
    });

    it('reads an interleaved L1 buffer placed below the interleaved address limit', () => {
        expect(parseAllocationFailure(operationError(BELOW_INTERLEAVED_ADDRESS_LIMIT))).toEqual({
            operationId: 240,
            operationName: 'ttnn.conv2d',
            kind: AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT,
            addressLimit: 1048576,
            allocatedAddress: 1015808,
        });
    });

    it('ignores an address-limit message without the address the allocator picked', () => {
        expect(
            parseAllocationFailure(operationError('Out of Memory: Cannot allocate at an address below 1048576.')),
        ).toBeNull();
    });

    it('reads a circular-buffer clash', () => {
        expect(parseAllocationFailure(operationError(CIRCULAR_BUFFERS_CLASH))).toMatchObject({
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
            coreRange: '[(x=0,y=0) - (x=4,y=7)]',
            l1BufferAddress: 600256,
            circularBufferRegionEnd: 621824,
        });
    });

    it('reads circular buffers that grow beyond L1', () => {
        expect(parseAllocationFailure(operationError(CIRCULAR_BUFFERS_BEYOND_L1_MESSAGE))).toMatchObject({
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
            coreRange: '[(x=0,y=0) - (x=7,y=7)]',
            circularBufferRegionEnd: 1600000,
            maxL1Bytes: 1499136,
        });
    });

    it('ignores errors that are not allocation failures', () => {
        expect(parseAllocationFailure(operationError('Shape mismatch', 'TypeError'))).toBeNull();
        expect(
            parseAllocationFailure(
                operationError("Operation 'ttnn.conv2d' started but never completed", 'incomplete_operation'),
            ),
        ).toBeNull();
        expect(parseAllocationFailure({ id: 240, name: 'ttnn.conv2d', error: null })).toBeNull();
    });
});

// The patterns the core-range search replaced, the reference on messages short enough for their quadratic cost.
const LAZY_PATTERNS: [AllocationFailureKind, RegExp][] = [
    [
        AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
        /Statically allocated circular buffers on core range (.+?) grow to (\d+) B which is beyond max L1 size of (\d+) B/,
    ],
    [
        AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
        /Statically allocated circular buffers in program \d+ clash with L1 buffers on core range (.+?)\. L1 buffer allocated at (\d+) and static circular buffer region ends at (\d+)/,
    ],
];

// Heads, tails and their pieces, with each line terminator JavaScript's `.` stops at
// and three look-alikes it doesn't stop at.
const FRAGMENTS = [
    BEYOND_L1_HEAD,
    BEYOND_L1_TAIL,
    CLASH_HEAD,
    CLASH_TAIL,
    CORE_RANGE,
    'Statically allocated circular buffers in program ',
    ' clash with L1 buffers on core range ',
    ' grow to ',
    ' B which is beyond max L1 size of ',
    ' B',
    '. L1 buffer allocated at ',
    ' and static circular buffer region ends at ',
    '1',
    '12',
    ' ',
    '.',
    'x',
    '\n',
    '\r',
    '\u2028',
    '\u2029',
    '\v',
    '\f',
    '\u0085',
];
const CRAFTED_MESSAGE_COUNT = 20_000;
const MAX_FRAGMENTS_PER_MESSAGE = 14;
const CRAFTED_MESSAGE_SEED = 2195;

// Deliberately unlike the other linear-time harnesses, in tests/parseMemoryConfigDevice.spec.ts and the backend's
// test_memory_config_parsing.py and allocation_failure_messages.py, this one reads its short message more often.

// Small enough that a parse whose cost grows with the square of the length fails these cases in under a second each.
// Lowering it loosens the bound: the fixed cost of the short message's extra calls weighs more as messages shrink, as
// it does on a cheap parse; on the cheapest here it lets a quadratic part reach about 1.8 times the linear, not 4/3.
const WORST_CASE_MESSAGE_LENGTH = 32 * 2 ** 10;
// The short message is this many times shorter and is read this many times as often, so both samples parse as much.
const SHORT_MESSAGE_DIVISOR = 8;
// Reads of the whole message: few enough that a sample often runs within one time slice on a busy runner. That makes
// a sample last well under a millisecond: fine for Node's performance.now(), which vitest keeps under jsdom, but too
// short for a browser's clamped timer.
const READS_PER_SAMPLE = 5;
const TIMED_SAMPLES = 25;
// A sample of the whole takes as long as the short message's in linear time, up to SHORT_MESSAGE_DIVISOR times as long
// in quadratic (about 5.8 and 2.75 for the self-checks' two quadratic reads), so keep this below both. At 2 it fails a
// parse once its quadratic part outgrows about 4/3 of its linear part; milder growth passes.
const MAX_SAMPLE_RATIO = 2;

type KindAndGroups = [AllocationFailureKind, ...(string | number)[]];

const CLASH_KIND_AND_GROUPS: KindAndGroups = [AllocationFailureKind.CIRCULAR_BUFFERS_CLASH, CORE_RANGE, 600256, 621824];

const getLazyPatternsMatch = (message: string): KindAndGroups | null => {
    for (const [kind, pattern] of LAZY_PATTERNS) {
        const match = message.match(pattern);

        if (match) {
            const [, coreRange, ...figures] = match;

            return [kind, coreRange, ...figures.map(Number)];
        }
    }

    return null;
};

// The parse's kind and the values the lazy patterns' groups held, in the groups' order.
const getKindAndGroups = (message: string): KindAndGroups | null => {
    const failure = parseAllocationFailure(operationError(message));

    if (failure?.kind === AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1) {
        return [failure.kind, failure.coreRange, failure.circularBufferRegionEnd, failure.maxL1Bytes];
    }

    if (failure?.kind === AllocationFailureKind.CIRCULAR_BUFFERS_CLASH) {
        return [failure.kind, failure.coreRange, failure.l1BufferAddress, failure.circularBufferRegionEnd];
    }

    return failure && [failure.kind];
};

// Park and Miller's minimal standard generator, so every run reads the same messages.
const getCraftedMessages = (count: number): string[] => {
    let state = CRAFTED_MESSAGE_SEED;
    const getRandomIndex = (length: number): number => {
        state = (state * 48271) % (2 ** 31 - 1);

        return Math.floor((state / 2 ** 31) * length);
    };

    return Array.from({ length: count }, () =>
        Array.from(
            { length: getRandomIndex(MAX_FRAGMENTS_PER_MESSAGE + 1) },
            () => FRAGMENTS[getRandomIndex(FRAGMENTS.length)],
        ).join(''),
    );
};

const getRepeated = (unit: string, length: number, prefix = ''): string =>
    prefix + unit.repeat(Math.floor(length / unit.length));

type TimedRead = (error: ReturnType<typeof operationError>) => unknown;

const getSampleMs = (read: TimedRead, error: ReturnType<typeof operationError>, reads: number): number => {
    const start = performance.now();

    for (let index = 0; index < reads; index++) {
        read(error);
    }

    return performance.now() - start;
};

// Holds a read to linear time by how it grows from a short message to the whole one, whatever the runner's speed.
const expectLinearTime = (getMessage: (length: number) => string, read: TimedRead = parseAllocationFailure): void => {
    const short = operationError(getMessage(WORST_CASE_MESSAGE_LENGTH / SHORT_MESSAGE_DIVISOR));
    const whole = operationError(getMessage(WORST_CASE_MESSAGE_LENGTH));
    let shortMs = Infinity;
    let wholeMs = Infinity;

    // In turns, so load that comes or goes slows both alike, and the fastest of each, as load only slows one down. As
    // both samples parse as many characters, load is as likely to delay either.
    for (let sample = 0; sample < TIMED_SAMPLES; sample++) {
        shortMs = Math.min(shortMs, getSampleMs(read, short, SHORT_MESSAGE_DIVISOR * READS_PER_SAMPLE));
        wholeMs = Math.min(wholeMs, getSampleMs(read, whole, READS_PER_SAMPLE));
    }

    expect(wholeMs, `the short message's sample in ${shortMs} ms, the whole's in ${wholeMs} ms`).toBeLessThan(
        MAX_SAMPLE_RATIO * shortMs,
    );
};

// Keeps the bound able to tell a linear read from a quadratic one should its constants be retuned. Neither read is the
// parse, so when these fail, the bound is at fault.
describe('expectLinearTime', () => {
    // The searches add up what they find here, or V8 drops them as unused.
    const searches = { found: 0 };

    // Searches for the character from every 16th position on: in a message of nothing else each search ends at once,
    // and in one without it each runs to the end, so the cost then grows with the square of the length.
    const getReadSearchingFor =
        (character: string): TimedRead =>
        ({ error }) => {
            const message = error?.error_message ?? '';

            for (let start = 0; start < message.length; start += 16) {
                searches.found += message.indexOf(character, start);
            }
        };

    it('passes a read whose cost grows with the length', () => {
        expectLinearTime((length) => 'x'.repeat(length), getReadSearchingFor('x'));
    });

    it('fails a read whose cost grows with the square of the length', () => {
        expect(() => expectLinearTime((length) => 'x'.repeat(length), getReadSearchingFor('\0'))).toThrow(
            "the short message's sample in",
        );
    });

    // The pair starts with the message's only character, so V8 tests it at every position in turn and a search's fixed
    // cost is lost in its scan, unlike a single character's. The first search starts at the second position, or V8 may
    // merge it with the loop's from the first.
    it('fails a read whose quadratic part is nearly three times its linear part', () => {
        const stride = WORST_CASE_MESSAGE_LENGTH / SHORT_MESSAGE_DIVISOR;
        const read: TimedRead = ({ error }) => {
            const message = error?.error_message ?? '';

            searches.found += message.indexOf('xy', 1);

            for (let start = 0; start < message.length; start += stride) {
                searches.found += message.indexOf('xy', start);
            }
        };

        expect(() => expectLinearTime((length) => 'x'.repeat(length), read)).toThrow("the short message's sample in");
    });
});

// The parity golden holds only messages tt-metal writes; these reach what the core-range search does on others.
describe('parseAllocationFailure on crafted circular-buffer messages', () => {
    it('reads a crafted message as the lazy patterns did', () => {
        const kinds = new Set<AllocationFailureKind | null>();

        getCraftedMessages(CRAFTED_MESSAGE_COUNT).forEach((message) => {
            const expected = getLazyPatternsMatch(message);

            expect(getKindAndGroups(message), JSON.stringify(message)).toEqual(expected);
            kinds.add(expected?.[0] ?? null);
        });

        expect(kinds).toEqual(
            new Set([
                AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
                AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
                null,
            ]),
        );
    });

    describe.each([
        ['beyond-L1', BEYOND_L1_HEAD, BEYOND_L1_TAIL],
        ['clash', CLASH_HEAD, CLASH_TAIL],
    ])('a %s core range', (_kind, head, tail) => {
        it.each([
            ['takes in a later head on its line', `${head}a ${head}b${tail}`, `a ${head}b`],
            ["stops at a line feed, leaving the next line's head to start its own", `${head}a\n${head}b${tail}`, 'b'],
            ['ends at the first tail', `${head}a${tail}${tail}`, 'a'],
            ['is never empty, so takes in a tail straight after the head', `${head}${tail}${tail}`, tail],
        ])('%s', (_case, message, coreRange) => {
            expect(getKindAndGroups(message)).toEqual(getLazyPatternsMatch(message));
            expect(parseAllocationFailure(operationError(message))).toMatchObject({ coreRange });
        });

        // Python's `.` reads these as ordinary characters, so the agent's copy runs on past them.
        it.each([
            ['a carriage return', '\r'],
            ['a line separator', '\u2028'],
            ['a paragraph separator', '\u2029'],
        ])('stops at %s, as at a line feed', (_name, terminator) => {
            const message = `${head}a${terminator}${head}b${tail}`;

            expect(getKindAndGroups(message)).toEqual(getLazyPatternsMatch(message));
            expect(parseAllocationFailure(operationError(message))).toMatchObject({ coreRange: 'b' });
        });
    });

    it.each([
        ['on the line of', ' '],
        ['on a line after', '\n'],
    ])('finds a clash %s a beyond-L1 head that has no tail', (_place, separator) => {
        const message = `${BEYOND_L1_HEAD}${CORE_RANGE}${separator}${CIRCULAR_BUFFERS_CLASH_MESSAGE}`;

        expect(getKindAndGroups(message)).toEqual(getLazyPatternsMatch(message));
        expect(getKindAndGroups(message)).toEqual(CLASH_KIND_AND_GROUPS);
    });

    it.each([
        ['beyond-L1 heads', '', BEYOND_L1_HEAD],
        ['clash heads', '', CLASH_HEAD],
        ['beyond-L1 near misses', '', `${BEYOND_L1_HEAD}x grow to 1 B which is beyond max L1 `],
        ['clash near misses', '', `${CLASH_HEAD}x. L1 buffer allocated at 1 and static `],
        ['lines that each hold a head', '', `${BEYOND_L1_HEAD}x\n`],
        ['digits after an out-of-memory prefix', 'Out of Memory: Not enough space to allocate ', '1'],
    ])('finds nothing in a long message of repeated %s, in linear time', (_unit, prefix, unit) => {
        expect(parseAllocationFailure(operationError(getRepeated(unit, WORST_CASE_MESSAGE_LENGTH, prefix)))).toBeNull();
        expectLinearTime((length) => getRepeated(unit, length, prefix));
    });

    it.each([
        ['on the line after a long run of near misses', `${CLASH_HEAD}x. L1 buffer allocated at 1 and static `, '\n'],
        ['after a long run of lines that each hold a beyond-L1 head', `${BEYOND_L1_HEAD}x\n`, ''],
    ])('finds a clash %s, in linear time', (_place, unit, separator) => {
        const getMessage = (length: number): string =>
            `${getRepeated(unit, length)}${separator}${CIRCULAR_BUFFERS_CLASH_MESSAGE}`;

        expect(getKindAndGroups(getMessage(WORST_CASE_MESSAGE_LENGTH))).toEqual(CLASH_KIND_AND_GROUPS);
        expectLinearTime(getMessage);
    });

    // The head and line-terminator patterns are global and shared, so no parse may leave a `lastIndex` for the next.
    it('reads a clash alike on every parse, after a beyond-L1 failure too', () => {
        const clash = operationError(CIRCULAR_BUFFERS_CLASH);
        const first = parseAllocationFailure(clash);

        expect(first).toMatchObject({
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
            coreRange: '[(x=0,y=0) - (x=4,y=7)]',
        });
        expect(parseAllocationFailure(clash)).toEqual(first);
        expect(parseAllocationFailure(operationError(CIRCULAR_BUFFERS_BEYOND_L1_MESSAGE))).toMatchObject({
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
        });
        expect(parseAllocationFailure(clash)).toEqual(first);
    });
});

// A message of each kind as tt-metal writes it, each figure a `{}` field.
const FIGURE_TEMPLATES: [AllocationFailureKind, string][] = [
    [
        AllocationFailureKind.BANK_OUT_OF_MEMORY,
        'Out of Memory: Not enough space to allocate {} B L1 buffer across {} banks, where each bank needs to store {} B, but bank size is {} B (allocated: {} B, free: {} B, largest free block: {} B)',
    ],
    [
        AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES,
        'Out of Memory: Not enough space after considering dependencies to allocate {} B L1 across {} banks ({} B per bank), bank size is {} B (allocated: {} B, free: {} B, largest free block: {} B). After subtracting 1 dependency range(s) and 0 additional occupied range(s), {} B remained placeable across 2 window(s), largest {} B',
    ],
    [
        AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT,
        'Out of Memory: Cannot allocate at an address below {}. Allocation at {}',
    ],
    [
        AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
        `${BEYOND_L1_HEAD}${CORE_RANGE} grow to {} B which is beyond max L1 size of {} B`,
    ],
    [
        AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
        `${CLASH_HEAD}${CORE_RANGE}. L1 buffer allocated at {} and static circular buffer region ends at {}`,
    ],
];

const FIGURE_CASES = FIGURE_TEMPLATES.flatMap(([kind, template]) =>
    Array.from({ length: template.split('{}').length - 1 }, (_, index) => ({ kind, template, field: index + 1 })),
);

// The largest unsigned 64-bit integer, which the parse reads.
const LARGEST_FIGURE = '18446744073709551615';

// The template with the figure in its 1-based field and a 1 in every other.
const getMessageWithFigure = (template: string, field: number, figure: string): string => {
    let index = 0;

    return template.replace(/\{\}/g, () => {
        index++;

        return index === field ? figure : '1';
    });
};

// As the agent's copy reads them, where `int` refuses the longer one; the parity golden holds only real figures.
describe('parseAllocationFailure on figures', () => {
    it('has a template for every kind', () => {
        expect(new Set(FIGURE_TEMPLATES.map(([kind]) => kind))).toEqual(new Set(Object.values(AllocationFailureKind)));
    });

    it.each(FIGURE_CASES)(
        'reads the largest 64-bit figure as figure $field of a $kind',
        ({ kind, template, field }) => {
            const failure = parseAllocationFailure(
                operationError(getMessageWithFigure(template, field, LARGEST_FIGURE)),
            );

            expect(failure?.kind).toBe(kind);
            expect(Object.values(failure ?? {})).toContain(Number(LARGEST_FIGURE));
        },
    );

    it.each(FIGURE_CASES)('reads a $kind whose figure $field is past 64 bits as no failure', ({ template, field }) => {
        ['18446744073709551616', '9'.repeat(40_000)].forEach((figure) => {
            expect(parseAllocationFailure(operationError(getMessageWithFigure(template, field, figure)))).toBeNull();
        });
    });

    // A conversion costs more than the run's length, so a crafted message would read in more than linear time.
    it('never converts a run of digits longer than the largest figure', () => {
        const toBigInt = vi.spyOn(window, 'BigInt');

        try {
            FIGURE_CASES.forEach(({ template, field }) => {
                parseAllocationFailure(operationError(getMessageWithFigure(template, field, '9'.repeat(40_000))));
            });

            expect(toBigInt).toHaveBeenCalled();
            expect(Math.max(...toBigInt.mock.calls.map(([value]) => String(value).length))).toBeLessThanOrEqual(
                LARGEST_FIGURE.length,
            );
        } finally {
            toBigInt.mockRestore();
        }
    });
});

describe('getAllocationFailureDetail', () => {
    const start = (name: string) => ({ node_type: NodeType.function_start, params: { name } }) as unknown as Node;

    it('gives the failure with the device operations whose launch it stopped', () => {
        expect(
            getAllocationFailureDetail({
                ...operationError(OUT_OF_MEMORY),
                device_operations: [start('ttnn.conv2d'), start('Conv2d')],
            }),
        ).toEqual({
            failure: parseAllocationFailure(operationError(OUT_OF_MEMORY)),
            failedDeviceOperations: ['Conv2d'],
        });
    });

    it('gives nothing for an error that is not an allocation failure', () => {
        expect(
            getAllocationFailureDetail({ ...operationError('Shape mismatch'), device_operations: [start('Conv2d')] }),
        ).toBeNull();
    });
});

describe('getAllocationFailureSummary', () => {
    it('states the free space only when the message reports it', () => {
        const legacy = parseAllocationFailure(operationError(LEGACY_OUT_OF_MEMORY))!;
        const current = parseAllocationFailure(operationError(OUT_OF_MEMORY))!;

        expect(getAllocationFailureSummary(legacy)).toBe(
            'Requested 3.13 MiB L1 across 4 banks (800 KiB per bank, bank size 1.32 MiB)',
        );
        expect(getAllocationFailureSummary(current)).toContain('; free 374 KiB, largest free block 293 KiB');
    });

    it("gives what remained placeable after the allocator's own free space", () => {
        const dependencies = parseAllocationFailure(operationError(OUT_OF_MEMORY_WITH_DEPENDENCIES))!;
        const older = parseAllocationFailure(operationError(OUT_OF_MEMORY_WITH_DEPENDENCIES_WITHOUT_PLACEABLE))!;

        expect(getAllocationFailureSummary(dependencies)).toBe(
            'Requested 4 KiB DRAM across 2 banks (2 KiB per bank, bank size 8 KiB); free 5 KiB, largest free block 3 KiB; placeable 2 KiB, largest placeable window 1 KiB',
        );
        expect(getAllocationFailureSummary(older)).toBe(
            'Requested 4 KiB DRAM across 2 banks (2 KiB per bank, bank size 8 KiB); free 5 KiB, largest free block 3 KiB',
        );
    });

    it('labels the buffer type for display', () => {
        const dependencies = parseAllocationFailure(
            operationError(OUT_OF_MEMORY_WITH_DEPENDENCIES.replace('B DRAM across', 'B L1_SMALL across')),
        )!;

        expect(getAllocationFailureSummary(dependencies)).toMatch(/^Requested 4 KiB L1 Small across 2 banks/);
    });

    it('gives the circular-buffer growth beyond L1 as sizes that compare', () => {
        const beyond = parseAllocationFailure(operationError(CIRCULAR_BUFFERS_BEYOND_L1_MESSAGE))!;

        expect(getAllocationFailureSummary(beyond)).toBe(
            'Circular buffers on [(x=0,y=0) - (x=7,y=7)] grow to 1.53 MiB, beyond the L1 size of 1.43 MiB',
        );
    });

    it('gives where an interleaved L1 buffer was placed against the limit, in hex when asked', () => {
        const belowLimit = parseAllocationFailure(operationError(BELOW_INTERLEAVED_ADDRESS_LIMIT))!;

        expect(getAllocationFailureSummary(belowLimit)).toBe(
            'Placed at 1015808, below the interleaved L1 address limit at 1048576',
        );
        expect(getAllocationFailureSummary(belowLimit, true)).toBe(
            'Placed at 0xF8000, below the interleaved L1 address limit at 0x100000',
        );
    });

    it('gives the circular-buffer clash as addresses, in hex when asked', () => {
        const clash = parseAllocationFailure(operationError(CIRCULAR_BUFFERS_CLASH))!;

        expect(getAllocationFailureSummary(clash)).toBe(
            'Circular buffers on [(x=0,y=0) - (x=4,y=7)] end at 621824, past an L1 buffer at 600256',
        );
        expect(getAllocationFailureSummary(clash, true)).toBe(
            'Circular buffers on [(x=0,y=0) - (x=4,y=7)] end at 0x97D00, past an L1 buffer at 0x928C0',
        );
    });
});

describe('getAllocationFailureDiagnosis', () => {
    const { NOT_ENOUGH_FREE_SPACE, FRAGMENTED, FREE_BLOCK_COULD_HOLD_IT, LARGER_THAN_EMPTY_BANK } =
        AllocationFailureReason;

    const bank = (overrides: Partial<BankAllocationFailure>) =>
        makeAllocationFailure({ bufferType: StringBufferType.DRAM, ...overrides });

    const diagnose = (message: string) =>
        getAllocationFailureDiagnosis(parseAllocationFailure(operationError(message))!);

    // The reason, with the detail matching a pattern.
    const matching = (reason: AllocationFailureReason, detail: RegExp) => ({
        reason,
        detail: expect.stringMatching(detail),
    });

    it('calls a request that free space covers but no single block holds fragmentation', () => {
        expect(
            getAllocationFailureDiagnosis(
                bank({ freeBytes: 1000000, largestFreeBlockBytes: 300000, bytesPerBank: 819200 }),
            ),
        ).toEqual({
            reason: FRAGMENTED,
            detail: '977 KiB free per bank, but no single block holds 800 KiB; the largest is 293 KiB.',
        });
    });

    it('gives the shortfall when there is not enough free space', () => {
        expect(diagnose(OUT_OF_MEMORY)).toEqual({
            reason: NOT_ENOUGH_FREE_SPACE,
            detail: 'Short by 426 KiB per bank: needs 800 KiB, 374 KiB free.',
        });
        expect(
            getAllocationFailureDiagnosis(bank({ freeBytes: 100, largestFreeBlockBytes: 100, bytesPerBank: 300 })),
        ).toEqual({ reason: NOT_ENOUGH_FREE_SPACE, detail: 'Short by 200 B per bank: needs 300 B, 100 B free.' });
    });

    it('calls free space exactly the request fragmentation, and a block exactly the request large enough', () => {
        expect(
            getAllocationFailureDiagnosis(bank({ freeBytes: 300, largestFreeBlockBytes: 299, bytesPerBank: 300 }))
                ?.reason,
        ).toBe(FRAGMENTED);
        expect(
            getAllocationFailureDiagnosis(bank({ freeBytes: 300, largestFreeBlockBytes: 300, bytesPerBank: 300 }))
                ?.reason,
        ).toBe(FREE_BLOCK_COULD_HOLD_IT);
    });

    it('gives L1 the same diagnosis as DRAM, since interleaved L1 can use the whole bank', () => {
        expect(
            getAllocationFailureDiagnosis(makeAllocationFailure({ freeBytes: 1000000, largestFreeBlockBytes: 300000 })),
        ).toEqual({
            reason: FRAGMENTED,
            detail: '977 KiB free per bank, but no single block holds 800 KiB; the largest is 293 KiB.',
        });
    });

    it('never calls it a shortfall when a free block is large enough', () => {
        const fits = { freeBytes: 1000000, largestFreeBlockBytes: 900000 };

        // tt-metal throws a different error when the block lies below the interleaved limit,
        // so the plain error gives no reason whatever the buffer type.
        expect(getAllocationFailureDiagnosis(makeAllocationFailure(fits))).toEqual({
            reason: FREE_BLOCK_COULD_HOLD_IT,
            detail: 'The largest free block, 879 KiB, could hold the 800 KiB per bank, but the allocator could not use it; the message does not say why.',
        });
        expect(getAllocationFailureDiagnosis(bank(fits))).toEqual(
            matching(FREE_BLOCK_COULD_HOLD_IT, /the message does not say why\.$/),
        );
        expect(
            getAllocationFailureDiagnosis(
                bank({ ...fits, kind: AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES }),
            ),
        ).toEqual(matching(FREE_BLOCK_COULD_HOLD_IT, /space reserved by other allocators overlaps it\.$/));
        expect(
            getAllocationFailureDiagnosis(
                makeAllocationFailure({ ...fits, kind: AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES }),
            ),
        ).toEqual(matching(FREE_BLOCK_COULD_HOLD_IT, /space reserved by other allocators overlaps it\.$/));
    });

    it("says other allocators' reservations split a block that would have held the request", () => {
        expect(diagnose(OUT_OF_MEMORY_WITH_DEPENDENCIES)).toEqual({
            reason: FREE_BLOCK_COULD_HOLD_IT,
            detail: "The largest free block, 3 KiB, could hold the 2 KiB per bank, but other allocators' reservations leave a placeable window of at most 1 KiB.",
        });
        expect(diagnose(OUT_OF_MEMORY_WITH_DEPENDENCIES.replace('B DRAM across', 'B L1 across'))).toEqual(
            matching(FREE_BLOCK_COULD_HOLD_IT, /placeable window of at most 1 KiB\.$/),
        );
    });

    it("diagnoses the dependency-aware error from the allocator's own figures when it was itself fragmented", () => {
        expect(diagnose(OUT_OF_MEMORY_WITH_DEPENDENCIES_FRAGMENTED)).toEqual({
            reason: FRAGMENTED,
            detail: '977 KiB free per bank, but no single block holds 800 KiB; the largest is 293 KiB.',
        });
    });

    it('says nothing about an older error that gives no free space', () => {
        expect(diagnose(LEGACY_OUT_OF_MEMORY)).toBeNull();
    });

    it('says when the request is larger than an empty bank, whether or not free space is reported', () => {
        const expected = {
            reason: LARGER_THAN_EMPTY_BANK,
            detail: 'Needs 1.91 MiB per bank, more than an empty bank holds (1.32 MiB): it cannot fit in this buffer type spread across 4 banks.',
        };

        expect(getAllocationFailureDiagnosis(makeAllocationFailure({ bytesPerBank: 2000000 }))).toEqual(expected);
        expect(
            getAllocationFailureDiagnosis(
                bank({ bytesPerBank: 2000000, freeBytes: 382720, largestFreeBlockBytes: 300000 }),
            ),
        ).toEqual(expected);
    });

    it('does not call a request exactly the bank size larger than an empty bank', () => {
        expect(
            getAllocationFailureDiagnosis(
                bank({ bytesPerBank: 1382720, freeBytes: 382720, largestFreeBlockBytes: 300000 }),
            )?.reason,
        ).toBe(NOT_ENOUGH_FREE_SPACE);
    });

    it('says an interleaved L1 buffer below the address limit lies outside the interleaved region', () => {
        const belowLimit = parseAllocationFailure(operationError(BELOW_INTERLEAVED_ADDRESS_LIMIT))!;

        expect(getAllocationFailureDiagnosis(belowLimit)).toEqual({
            reason: AllocationFailureReason.OUTSIDE_INTERLEAVED_REGION,
            detail: 'A free block could hold it, but the allocator placed it at 1015808, 32 KiB below the interleaved region, which starts at 1048576: an interleaved L1 buffer may use only the interleaved region.',
        });
        expect(getAllocationFailureDiagnosis(belowLimit, true)?.detail).toContain(
            'placed it at 0xF8000, 32 KiB below the interleaved region, which starts at 0x100000',
        );
    });

    it('gives how far circular buffers run past L1', () => {
        expect(diagnose(CIRCULAR_BUFFERS_BEYOND_L1_MESSAGE)).toEqual({
            reason: AllocationFailureReason.BEYOND_END_OF_L1,
            detail: 'The circular buffers run 99 KiB past the end of L1.',
        });
    });

    it('gives the circular-buffer clash overlap, with the address in hex when asked', () => {
        const clash = parseAllocationFailure(operationError(CIRCULAR_BUFFERS_CLASH))!;

        expect(getAllocationFailureDiagnosis(clash)).toEqual({
            reason: AllocationFailureReason.OVERLAPS_L1_BUFFER,
            detail: 'The circular buffers overlap the L1 buffer at 600256 by 21 KiB.',
        });
        expect(getAllocationFailureDiagnosis(clash, true)?.detail).toBe(
            'The circular buffers overlap the L1 buffer at 0x928C0 by 21 KiB.',
        );
    });

    it('has a label for every reason', () => {
        Object.values(AllocationFailureReason).forEach((reason) => {
            expect(ALLOCATION_FAILURE_REASON_LABELS[reason]).toBeTruthy();
        });
    });
});
