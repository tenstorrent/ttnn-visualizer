// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AllocationFailureKind, AllocationFailureReason } from '../definitions/AllocationFailure';
import {
    AllocationFailure,
    AllocationFailureDetail,
    AllocationFailureDiagnosis,
    BankAllocationFailure,
    CircularBufferCoreRange,
} from '../model/AllocationFailure';
import { Operation } from '../model/APIData';
import { StringBufferTypeLabel, toStringBufferType } from '../model/BufferType';
import { formatMemorySize, formatSize, getMemoryAddress } from './math';
import assertNever from './assertNever';
import { getFailedDeviceOperationNames } from './scopeOutcomes';

// Each pattern restates a tt-metal format string; when a message stops matching, that
// source is where the format moved. None is anchored: the stored message wraps the
// text in a `TT_FATAL @ file:line:` / `TT_THROW` header and a trailing backtrace.

// `tt_metal/impl/allocator/bank_manager.cpp`. Older tt-metal ends at "bank size is
// only {} B", without the allocator statistics.
const BANK_OUT_OF_MEMORY_PATTERN =
    /Out of Memory: Not enough space to allocate (\d+) B (\w+) buffer across (\d+) banks, where each bank needs to store (\d+) B, but bank size is (?:only )?(\d+) B(?: \(allocated: (\d+) B, free: (\d+) B, largest free block: (\d+) B\))?/;

// `tt_metal/impl/allocator/bank_manager.cpp`. Older tt-metal ends at the allocator
// statistics, without what remained placeable after subtracting dependencies.
const BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES_PATTERN =
    /Out of Memory: Not enough space after considering dependencies to allocate (\d+) B (\w+) across (\d+) banks \((\d+) B per bank\), bank size is (\d+) B \(allocated: (\d+) B, free: (\d+) B, largest free block: (\d+) B\)(?:\. After subtracting \d+ dependency range\(s\) and \d+ additional occupied range\(s\), (\d+) B remained placeable across \d+ window\(s\), largest (\d+) B)?/;

// `tt_metal/impl/allocator/algorithms/free_list_opt.cpp`. Only an interleaved L1 buffer has an
// address limit, so this names no buffer type. Only reports from tt-metal between its #30386
// (the errors table) and #31987 (the limit equal to the L1 allocator's offset) can carry it.
const BELOW_INTERLEAVED_ADDRESS_LIMIT_PATTERN =
    /Out of Memory: Cannot allocate at an address below (\d+)\. Allocation at (\d+)/;

// Read as `head(.+?)tail` by `getCoreRangeMatch` (`matchAll` needs a global head), in linear time only while each head
// and tail starts with literal text, can't match a line terminator and has no `.*`, `.+` or nested quantifier.
interface CoreRangePattern {
    head: RegExp;
    tail: RegExp;
}

// `tt_metal/impl/program/program.cpp`
const CIRCULAR_BUFFERS_BEYOND_L1_PATTERN: CoreRangePattern = {
    head: /Statically allocated circular buffers on core range /g,
    tail: / grow to (\d+) B which is beyond max L1 size of (\d+) B/,
};

// `tt_metal/impl/program/program.cpp`
const CIRCULAR_BUFFERS_CLASH_PATTERN: CoreRangePattern = {
    head: /Statically allocated circular buffers in program \d+ clash with L1 buffers on core range /g,
    tail: /\. L1 buffer allocated at (\d+) and static circular buffer region ends at (\d+)/,
};

// tt-metal writes each figure from an unsigned 64-bit integer, and the agent's copy reads no larger one. The length
// is checked first, so a crafted run of digits is never converted.
const MAX_FIGURE = 2n ** 64n - 1n;
const MAX_FIGURE_DIGITS = MAX_FIGURE.toString().length;

// What `.` does not match without the `s` flag. Global for `lastIndex`, which is set before each `exec`.
const LINE_TERMINATOR = /[\n\r\u2028\u2029]/g;

/**
 * The groups `String.match` finds for `head(.+?)tail`, in linear time: as `.` stops at a line
 * terminator, a line's later heads can match only if its first one does.
 *
 * Mirrored as `_search_core_range` in `backend/ttnn_visualizer/agent/allocation_failures.py`.
 */
const getCoreRangeMatch = (message: string, { head, tail }: CoreRangePattern): string[] | null => {
    let nextLine = 0;

    for (const found of message.matchAll(head)) {
        if (found.index >= nextLine) {
            const coreRangeStart = found.index + found[0].length;
            LINE_TERMINATOR.lastIndex = coreRangeStart;
            const lineEnd = LINE_TERMINATOR.exec(message)?.index ?? message.length;
            // `.+?` takes at least one character.
            const match = tail.exec(message.slice(coreRangeStart + 1, lineEnd));

            if (match) {
                return [message.slice(coreRangeStart, coreRangeStart + 1 + match.index), ...match.slice(1)];
            }

            nextLine = lineEnd + 1;
        }
    }

    return null;
};

/**
 * Whether each digit run a pattern captured is a figure tt-metal can write; a message with any other is malformed.
 *
 * Mirrored as `_are_figures` in `backend/ttnn_visualizer/agent/allocation_failures.py`.
 */
const areFigures = (...values: (string | undefined)[]): boolean =>
    values.every((value) => value === undefined || (value.length <= MAX_FIGURE_DIGITS && BigInt(value) <= MAX_FIGURE));

const toNumber = (value: string | undefined): number | null => (value === undefined ? null : Number(value));

/**
 * The allocation failure an operation's error records, or `null` for any other error.
 *
 * Takes the operation rather than its error: the nested error the API returns leaves
 * out the operation's id and name (`ErrorRecord.to_nested_dict`).
 *
 * Mirrored as `parse_allocation_failure` in `backend/ttnn_visualizer/agent/allocation_failures.py`.
 */
export const parseAllocationFailure = ({
    id,
    name,
    error,
}: Pick<Operation, 'id' | 'name' | 'error'>): AllocationFailure | null => {
    const message = error?.error_message;

    if (typeof message !== 'string') {
        return null;
    }

    const operation = { operationId: id, operationName: name };

    const bankMatch = message.match(BANK_OUT_OF_MEMORY_PATTERN);

    if (bankMatch) {
        const [, size, bufferType, numBanks, perBank, bankSize, allocated, free, largestFree] = bankMatch;

        if (!areFigures(size, numBanks, perBank, bankSize, allocated, free, largestFree)) {
            return null;
        }

        return {
            ...operation,
            kind: AllocationFailureKind.BANK_OUT_OF_MEMORY,
            bufferType: toStringBufferType(bufferType),
            requestedBytes: Number(size),
            numBanks: Number(numBanks),
            bytesPerBank: Number(perBank),
            bankSizeBytes: Number(bankSize),
            allocatedBytes: toNumber(allocated),
            freeBytes: toNumber(free),
            largestFreeBlockBytes: toNumber(largestFree),
            placeableBytes: null,
            largestPlaceableBytes: null,
        };
    }

    const dependenciesMatch = message.match(BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES_PATTERN);

    if (dependenciesMatch) {
        const [, size, bufferType, numBanks, perBank, bankSize, allocated, free, largestFree, placeable, largest] =
            dependenciesMatch;

        if (!areFigures(size, numBanks, perBank, bankSize, allocated, free, largestFree, placeable, largest)) {
            return null;
        }

        return {
            ...operation,
            kind: AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES,
            bufferType: toStringBufferType(bufferType),
            requestedBytes: Number(size),
            numBanks: Number(numBanks),
            bytesPerBank: Number(perBank),
            bankSizeBytes: Number(bankSize),
            allocatedBytes: toNumber(allocated),
            freeBytes: toNumber(free),
            largestFreeBlockBytes: toNumber(largestFree),
            placeableBytes: toNumber(placeable),
            largestPlaceableBytes: toNumber(largest),
        };
    }

    const limitMatch = message.match(BELOW_INTERLEAVED_ADDRESS_LIMIT_PATTERN);

    if (limitMatch) {
        const [, addressLimit, allocatedAddress] = limitMatch;

        if (!areFigures(addressLimit, allocatedAddress)) {
            return null;
        }

        return {
            ...operation,
            kind: AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT,
            addressLimit: Number(addressLimit),
            allocatedAddress: Number(allocatedAddress),
        };
    }

    const beyondMatch = getCoreRangeMatch(message, CIRCULAR_BUFFERS_BEYOND_L1_PATTERN);

    if (beyondMatch) {
        const [coreRange, regionEnd, maxL1] = beyondMatch;

        if (!areFigures(regionEnd, maxL1)) {
            return null;
        }

        return {
            ...operation,
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
            coreRange,
            circularBufferRegionEnd: Number(regionEnd),
            maxL1Bytes: Number(maxL1),
        };
    }

    const clashMatch = getCoreRangeMatch(message, CIRCULAR_BUFFERS_CLASH_PATTERN);

    if (clashMatch) {
        const [coreRange, l1Address, regionEnd] = clashMatch;

        if (!areFigures(l1Address, regionEnd)) {
            return null;
        }

        return {
            ...operation,
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
            coreRange,
            l1BufferAddress: Number(l1Address),
            circularBufferRegionEnd: Number(regionEnd),
        };
    }

    return null;
};

/**
 * The allocation failure an operation's error records, and the device operations whose
 * launch it stopped; `null` for any other error. Walks the captured graph only for a failure.
 */
export const getAllocationFailureDetail = (
    operation: Pick<Operation, 'id' | 'name' | 'error' | 'device_operations'>,
): AllocationFailureDetail | null => {
    const failure = parseAllocationFailure(operation);

    return failure
        ? { failure, failedDeviceOperations: getFailedDeviceOperationNames(operation.device_operations) }
        : null;
};

const formatBytes = (bytes: number): string => formatMemorySize(bytes);

// A string iterates by code point, so this counts as the server does without building an array.
const getCodePointCount = (text: string): number => {
    let count = 0;

    for (const _codePoint of text) {
        count += 1;
    }

    return count;
};

// A cut range would otherwise read as the whole one. Both lengths count code points, as the server does.
const getCoreRangeLabel = ({ coreRange, coreRangeFullLength }: CircularBufferCoreRange): string =>
    coreRangeFullLength === undefined
        ? coreRange
        : `${coreRange}… (first ${formatSize(getCodePointCount(coreRange))} of ${formatSize(coreRangeFullLength)} characters)`;

/** One line describing what the allocation asked for against what was available. */
export const getAllocationFailureSummary = (failure: AllocationFailure, showHex = false): string => {
    switch (failure.kind) {
        case AllocationFailureKind.BANK_OUT_OF_MEMORY:
        case AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES: {
            const bufferType = failure.bufferType ? ` ${StringBufferTypeLabel[failure.bufferType]}` : '';
            const request =
                `Requested ${formatBytes(failure.requestedBytes)}${bufferType} across ${failure.numBanks} banks ` +
                `(${formatBytes(failure.bytesPerBank)} per bank, bank size ${formatBytes(failure.bankSizeBytes)})`;

            if (failure.freeBytes === null || failure.largestFreeBlockBytes === null) {
                return request;
            }

            const free = `${request}; free ${formatBytes(failure.freeBytes)}, largest free block ${formatBytes(failure.largestFreeBlockBytes)}`;

            // Placeable is what is left of the free blocks large enough for the request once
            // other allocators' ranges are taken out, so it adds to the free figures rather
            // than standing in for them.
            if (failure.placeableBytes !== null && failure.largestPlaceableBytes !== null) {
                return `${free}; placeable ${formatBytes(failure.placeableBytes)}, largest placeable window ${formatBytes(failure.largestPlaceableBytes)}`;
            }

            return free;
        }
        case AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT:
            return `Placed at ${getMemoryAddress(failure.allocatedAddress, showHex)}, below the interleaved L1 address limit at ${getMemoryAddress(failure.addressLimit, showHex)}`;
        case AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1:
            return `Circular buffers on ${getCoreRangeLabel(failure)} grow to ${formatBytes(failure.circularBufferRegionEnd)}, beyond the L1 size of ${formatBytes(failure.maxL1Bytes)}`;
        case AllocationFailureKind.CIRCULAR_BUFFERS_CLASH:
            return `Circular buffers on ${getCoreRangeLabel(failure)} end at ${getMemoryAddress(failure.circularBufferRegionEnd, showHex)}, past an L1 buffer at ${getMemoryAddress(failure.l1BufferAddress, showHex)}`;
        default:
            return assertNever(failure);
    }
};

const diagnose = (reason: AllocationFailureReason, detail: string): AllocationFailureDiagnosis => ({ reason, detail });

const getBankFailureDiagnosis = (failure: BankAllocationFailure): AllocationFailureDiagnosis | null => {
    const { bytesPerBank, freeBytes: free, largestFreeBlockBytes: largest } = failure;
    const needed = formatBytes(bytesPerBank);

    // Ahead of the free figures: no amount of freeing makes room for this.
    if (bytesPerBank > failure.bankSizeBytes) {
        return diagnose(
            AllocationFailureReason.LARGER_THAN_EMPTY_BANK,
            `Needs ${needed} per bank, more than an empty bank holds (${formatBytes(failure.bankSizeBytes)}): it cannot fit in this buffer type spread across ${failure.numBanks} banks.`,
        );
    }

    if (free === null || largest === null) {
        // Older tt-metal reports only the bank size, so there is nothing to compare against.
        return null;
    }

    if (largest >= bytesPerBank) {
        const fits = `The largest free block, ${formatBytes(largest)}, could hold the ${needed} per bank`;

        if (failure.kind !== AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES) {
            // The plain error fires only when no free block is large enough; a block that ends
            // up here was outgrown by the request rounded up to the minimum allocation size.
            // A block below the interleaved limit throws BELOW_INTERLEAVED_ADDRESS_LIMIT instead.
            return diagnose(
                AllocationFailureReason.FREE_BLOCK_COULD_HOLD_IT,
                `${fits}, but the allocator could not use it; the message does not say why.`,
            );
        }

        const detail =
            failure.largestPlaceableBytes === null
                ? `${fits}, but space reserved by other allocators overlaps it.`
                : `${fits}, but other allocators' reservations leave a placeable window of at most ${formatBytes(failure.largestPlaceableBytes)}.`;

        return diagnose(AllocationFailureReason.FREE_BLOCK_COULD_HOLD_IT, detail);
    }

    if (free >= bytesPerBank) {
        return diagnose(
            AllocationFailureReason.FRAGMENTED,
            `${formatBytes(free)} free per bank, but no single block holds ${needed}; the largest is ${formatBytes(largest)}.`,
        );
    }

    return diagnose(
        AllocationFailureReason.NOT_ENOUGH_FREE_SPACE,
        `Short by ${formatBytes(bytesPerBank - free)} per bank: needs ${needed}, ${formatBytes(free)} free.`,
    );
};

/**
 * Why the allocation did not fit, from its figures; `null` when they cannot say.
 * Mirrored as `diagnose` in `backend/ttnn_visualizer/agent/allocation_failures.py`.
 */
export const getAllocationFailureDiagnosis = (
    failure: AllocationFailure,
    showHex = false,
): AllocationFailureDiagnosis | null => {
    switch (failure.kind) {
        case AllocationFailureKind.BANK_OUT_OF_MEMORY:
        case AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES:
            return getBankFailureDiagnosis(failure);
        case AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT:
            return diagnose(
                AllocationFailureReason.OUTSIDE_INTERLEAVED_REGION,
                `A free block could hold it, but the allocator placed it at ${getMemoryAddress(failure.allocatedAddress, showHex)}, ${formatBytes(failure.addressLimit - failure.allocatedAddress)} below the interleaved region, which starts at ${getMemoryAddress(failure.addressLimit, showHex)}: an interleaved L1 buffer may use only the interleaved region.`,
            );
        case AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1:
            return diagnose(
                AllocationFailureReason.BEYOND_END_OF_L1,
                `The circular buffers run ${formatBytes(failure.circularBufferRegionEnd - failure.maxL1Bytes)} past the end of L1.`,
            );
        case AllocationFailureKind.CIRCULAR_BUFFERS_CLASH:
            return diagnose(
                AllocationFailureReason.OVERLAPS_L1_BUFFER,
                `The circular buffers overlap the L1 buffer at ${getMemoryAddress(failure.l1BufferAddress, showHex)} by ${formatBytes(failure.circularBufferRegionEnd - failure.l1BufferAddress)}.`,
            );
        default:
            return assertNever(failure);
    }
};
