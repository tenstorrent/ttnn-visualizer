// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { AllocationFailureKind } from '../src/definitions/AllocationFailure';
import { DramFallbackSignal } from '../src/definitions/DramFallback';
import { toAllocationFailureDetail, toDramFallback } from '../src/functions/failureResponses';
import { getAllocationFailureSummary } from '../src/functions/parseAllocationFailure';
import { AllocationFailure, AllocationFailureResponseEntry } from '../src/model/AllocationFailure';
import { DramFallback } from '../src/model/DramFallback';
import { toAllocationFailureResponse, toDramFallbackResponse } from './helpers/failureResponses';
import { indexedCases } from './helpers/parityGolden';
import golden from './data/agentFailureParity.json';

// `GET /api/allocation-failures` and `GET /api/dram-fallbacks` send the agent ports' answers as
// they are; `test_report_failure_routes.py` and the adapter parity test pin that. The golden holds
// the same answers in the app's shape, through `_camel_keys` and `_app_fallback`. So the mappers
// are right exactly when each served key camel-cases to the app's, and they round-trip. #2460

// `_camel` in `test_agent_failure_parity.py`.
const camel = (key: string) => key.replace(/_([a-z0-9])/g, (_, letter: string) => letter.toUpperCase());

const camelKeys = (entry: object) => Object.keys(entry).map(camel).sort();

// With the route's cut core ranges, so renaming the field that marks a cut fails on one side or the other.
const failures = [...golden.allocationFailures, ...golden.listedAllocationFailures]
    .filter(({ failure }) => failure !== null)
    .map(({ failure }) => ({ ...failure, operationId: 7, operationName: 'ttnn.conv2d' }) as AllocationFailure);

const fallbacks = golden.dramFallbacks.flatMap(({ fallbacks: entries }) =>
    (entries as [number, unknown][]).map(([, fallback]) => fallback as DramFallback),
);

describe('toAllocationFailureDetail', () => {
    it('meets every failure kind the golden holds', () => {
        expect(new Set(failures.map(({ kind }) => kind)).size).toBe(5);
    });

    it('meets a core range the route cut', () => {
        const listed = golden.listedAllocationFailures.map(({ failure }) => failure);

        expect(listed.length).toBeGreaterThan(0);
        listed.forEach((failure) => expect(failure).toHaveProperty('coreRangeFullLength'));
    });

    it.each(indexedCases(failures))('case %i: names each field as the golden does', (_, failure) => {
        const {
            operation_id: operationId,
            operation_name: operationName,
            failure: served,
        } = toAllocationFailureResponse({ failure, failedDeviceOperations: [] });
        const { operationId: _id, operationName: _name, ...fields } = failure;

        expect(camelKeys(served)).toEqual(Object.keys(fields).sort());
        expect([operationId, operationName]).toEqual([7, 'ttnn.conv2d']);
    });

    it.each(indexedCases(failures))('case %i: reads back as the app parsed it', (_, failure) => {
        const detail = { failure, failedDeviceOperations: ['Conv2dDeviceOperation'] };

        expect(toAllocationFailureDetail(toAllocationFailureResponse(detail))).toEqual(detail);
    });
});

// A cut core range in the shape the route sends: its first characters, with the whole one's length.
const CUT_CORE_RANGE = '{(x=0,y=0) - (x=7,y=7)}'.repeat(100).slice(0, 1000);

const getCutCoreRangeEntry = (failure: AllocationFailureResponseEntry['failure']): AllocationFailureResponseEntry => ({
    operation_id: 7,
    operation_name: 'ttnn.conv2d',
    failure,
    failed_device_operations: [],
});

const cutCoreRangeEntries: [string, AllocationFailureResponseEntry, string][] = [
    [
        'beyond-L1',
        getCutCoreRangeEntry({
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
            core_range: CUT_CORE_RANGE,
            core_range_full_length: 2300,
            circular_buffer_region_end: 1600000,
            max_l1_bytes: 1499136,
        }),
        'grow to 1.53 MiB, beyond the L1 size of 1.43 MiB',
    ],
    [
        'clash',
        getCutCoreRangeEntry({
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
            core_range: CUT_CORE_RANGE,
            core_range_full_length: 2300,
            circular_buffer_region_end: 621824,
            l1_buffer_address: 600256,
        }),
        'end at 621824, past an L1 buffer at 600256',
    ],
];

describe('a core range the route cut', () => {
    it.each(cutCoreRangeEntries)('keeps its full length on a %s failure', (_kind, entry) => {
        const detail = toAllocationFailureDetail(entry);

        expect(detail.failure).toMatchObject({ coreRange: CUT_CORE_RANGE, coreRangeFullLength: 2300 });
        expect(toAllocationFailureResponse(detail)).toEqual(entry);
    });

    it.each(cutCoreRangeEntries)("is marked as cut in a %s failure's summary", (_kind, entry, figures) => {
        expect(getAllocationFailureSummary(toAllocationFailureDetail(entry).failure)).toBe(
            `Circular buffers on ${CUT_CORE_RANGE}… (first 1,000 of 2,300 characters) ${figures}`,
        );
    });

    it('counts the characters shown as the server counts the full length', () => {
        const coreRange = '\u{1F600}'.repeat(3);
        const entry = getCutCoreRangeEntry({
            kind: AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
            core_range: coreRange,
            core_range_full_length: 10,
            circular_buffer_region_end: 1600000,
            max_l1_bytes: 1499136,
        });

        expect(getAllocationFailureSummary(toAllocationFailureDetail(entry).failure)).toBe(
            `Circular buffers on ${coreRange}… (first 3 of 10 characters) grow to 1.53 MiB, beyond the L1 size of 1.43 MiB`,
        );
    });
});

describe('toDramFallback', () => {
    it('meets every signal in the golden', () => {
        expect(new Set(fallbacks.map(({ signal }) => signal))).toEqual(new Set(Object.values(DramFallbackSignal)));
    });

    it.each(indexedCases(fallbacks))('case %i: names each field as the golden does', (_, fallback) => {
        expect(camelKeys(toDramFallbackResponse(fallback))).toEqual(Object.keys(fallback).sort());
    });

    it.each(indexedCases(fallbacks))('case %i: reads back as the app inferred it', (_, fallback) => {
        expect(toDramFallback(toDramFallbackResponse(fallback))).toEqual(fallback);
    });

    it('reads a requested buffer type by the name the server sends', () => {
        expect(
            toDramFallback({
                operation_id: 3,
                dram_output_count: 1,
                output_count: 2,
                signal: 'argument_mismatch' as DramFallback['signal'],
                requested_buffer_type: 'L1_SMALL',
            } as Parameters<typeof toDramFallback>[0]),
        ).toMatchObject({ requestedBufferType: 3 });
    });
});
