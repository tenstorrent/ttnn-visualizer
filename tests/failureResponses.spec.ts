// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { DramFallbackSignal } from '../src/definitions/DramFallback';
import { toAllocationFailureDetail, toDramFallback } from '../src/functions/failureResponses';
import { AllocationFailure } from '../src/model/AllocationFailure';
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

const failures = golden.allocationFailures
    .filter(({ failure }) => failure !== null)
    .map(({ failure }) => ({ ...failure, operationId: 7, operationName: 'ttnn.conv2d' }) as AllocationFailure);

const fallbacks = golden.dramFallbacks.flatMap(({ fallbacks: entries }) =>
    (entries as [number, unknown][]).map(([, fallback]) => fallback as DramFallback),
);

describe('toAllocationFailureDetail', () => {
    it('meets every failure kind the golden holds', () => {
        expect(new Set(failures.map(({ kind }) => kind)).size).toBe(5);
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
