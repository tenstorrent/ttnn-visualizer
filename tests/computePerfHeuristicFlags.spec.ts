// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { BoundAnalysis, BoundType } from '../src/definitions/PerfTable';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { PerfHeuristicFlag } from '../src/definitions/PerfHeuristics';
import { OpType } from '../src/definitions/Performance';
import {
    LOW_UTILISATION_UNMODELLED_NOTE,
    annotatePerfHeuristicFlags,
} from '../src/functions/computePerfHeuristicFlags';
import { DEFAULT_MAX_CORES } from '../src/functions/getCoreCount';
import { makeAllocationFailure } from './helpers/allocationFailure';
import { makeDramFallback } from './helpers/dramFallback';

const MAX_CORES = DEFAULT_MAX_CORES;

const makeRow = (overrides: Partial<TypedPerfTableRow> = {}): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        raw_op_code: 'Matmul',
        op_code: 'Matmul',
        total_percent: 5,
        bound: null,
        dram_percent: null,
        flops_percent: null,
        pm_ideal_ns: null,
        device_time: null,
        cores: null,
        hash: null,
        cache_hit: null,
        isFirstHashOccurrence: true,
        ...overrides,
    }) as TypedPerfTableRow;

const getFlags = (overrides: Partial<TypedPerfTableRow> = {}, maxCores = MAX_CORES): PerfHeuristicFlag[] =>
    annotatePerfHeuristicFlags([makeRow(overrides)], maxCores)[0].heuristicFlags ?? [];

describe('annotatePerfHeuristicFlags', () => {
    describe('allocation failure', () => {
        const failure = makeAllocationFailure();

        it('flags a row whose operation recorded an allocation failure, with its figures', () => {
            const [row] = annotatePerfHeuristicFlags([makeRow({ allocation_failure: failure })], MAX_CORES);

            expect(row.heuristicFlags).toContain(PerfHeuristicFlag.ALLOCATION_FAILURE);
            expect(row.heuristicFlagDetails?.[PerfHeuristicFlag.ALLOCATION_FAILURE]).toBe(
                'Requested 3.13 MiB L1 across 4 banks (800 KiB per bank, bank size 1.32 MiB)',
            );
        });

        it('is not muted below MIN_TOTAL_PERCENT', () => {
            expect(getFlags({ allocation_failure: failure, total_percent: 0.01 })).toContain(
                PerfHeuristicFlag.ALLOCATION_FAILURE,
            );
        });

        it('is not muted on a row ineligible for heuristics', () => {
            expect(getFlags({ allocation_failure: failure, bound: BoundType.HOST })).toEqual([
                PerfHeuristicFlag.ALLOCATION_FAILURE,
            ]);
        });

        it('is absent without a recorded failure', () => {
            expect(getFlags({ allocation_failure: null })).not.toContain(PerfHeuristicFlag.ALLOCATION_FAILURE);
        });
    });

    describe('DRAM fallback', () => {
        const fallback = makeDramFallback();

        it('flags a row whose operation likely fell back to DRAM, with what it asked for', () => {
            const [row] = annotatePerfHeuristicFlags([makeRow({ dram_fallback: fallback })], MAX_CORES);

            expect(row.heuristicFlags).toContain(PerfHeuristicFlag.DRAM_FALLBACK);
            expect(row.heuristicFlagDetails?.[PerfHeuristicFlag.DRAM_FALLBACK]).toBe(
                'Requested L1; 1 of 1 outputs in DRAM.',
            );
        });

        // The cost of the fallback lands on the ops that read the output, not on this row.
        it('is not muted below MIN_TOTAL_PERCENT', () => {
            expect(getFlags({ dram_fallback: fallback, total_percent: 0.01 })).toContain(
                PerfHeuristicFlag.DRAM_FALLBACK,
            );
        });

        // Inferred, unlike an allocation failure, so the eligibility gate applies.
        it.each([
            ['a signpost', { op_type: OpType.SIGNPOST }],
            ['a host-bound row', { bound: BoundType.HOST }],
            ['a missing row', { missing: true }],
        ])('is muted on %s', (_, overrides) => {
            expect(getFlags({ dram_fallback: fallback, ...overrides })).not.toContain(PerfHeuristicFlag.DRAM_FALLBACK);
        });

        it('is absent without a fallback', () => {
            expect(getFlags({ dram_fallback: null })).not.toContain(PerfHeuristicFlag.DRAM_FALLBACK);
        });

        it('sits after a recorded allocation failure on the same row', () => {
            const flags = getFlags({ allocation_failure: makeAllocationFailure(), dram_fallback: fallback });

            expect(flags.slice(0, 2)).toEqual([PerfHeuristicFlag.ALLOCATION_FAILURE, PerfHeuristicFlag.DRAM_FALLBACK]);
        });

        // The recorded failure bypasses the eligibility gate; the inferred fallback does not.
        it('leaves only the recorded failure on an ineligible row', () => {
            expect(
                getFlags({
                    allocation_failure: makeAllocationFailure(),
                    dram_fallback: fallback,
                    bound: BoundType.HOST,
                }),
            ).toEqual([PerfHeuristicFlag.ALLOCATION_FAILURE]);
        });
    });

    it('flags DRAM-bound when bound is DRAM', () => {
        expect(getFlags({ bound: BoundType.DRAM })).toContain(PerfHeuristicFlag.DRAM_BOUND);
    });

    it('flags DRAM-bound for SLOW ops when DRAM percent dominates FLOPS percent', () => {
        expect(getFlags({ bound: BoundType.SLOW, dram_percent: 80, flops_percent: 20 })).toContain(
            PerfHeuristicFlag.DRAM_BOUND,
        );
    });

    it('does not flag DRAM-bound for BoundType.BOTH', () => {
        expect(getFlags({ bound: BoundType.BOTH, dram_percent: 90 })).not.toContain(PerfHeuristicFlag.DRAM_BOUND);
    });

    it('does not flag DRAM-bound below MIN_TOTAL_PERCENT', () => {
        expect(getFlags({ bound: BoundType.DRAM, total_percent: 0.1 })).not.toContain(PerfHeuristicFlag.DRAM_BOUND);
    });

    it('flags low utilisation when pm_ideal_ns is valid and utilisation is below threshold', () => {
        expect(
            getFlags({
                pm_ideal_ns: 1000,
                device_time: 1000,
                cores: 64,
            }),
        ).toContain(PerfHeuristicFlag.LOW_UTILISATION);
    });

    it('does not flag low utilisation when pm_ideal_ns is absent', () => {
        expect(
            getFlags({
                pm_ideal_ns: null,
                device_time: 1000,
                cores: 8,
            }),
        ).not.toContain(PerfHeuristicFlag.LOW_UTILISATION);
    });

    describe('perf model placeholder', () => {
        // A 127 µs op on every core: a utilisation near zero, if 1 ns were a modelled ideal time.
        const placeholder: Partial<TypedPerfTableRow> = { pm_ideal_ns: 1, device_time: 127, cores: 64 };

        const annotate = (overrides: Partial<TypedPerfTableRow> = {}): TypedPerfTableRow =>
            annotatePerfHeuristicFlags([makeRow({ ...placeholder, ...overrides })], MAX_CORES)[0];

        it('never flags low utilisation from a 1 ns ideal time', () => {
            expect(getFlags(placeholder)).not.toContain(PerfHeuristicFlag.LOW_UTILISATION);
        });

        it('gives the utilisation-unknown note where the low-utilisation check reads the row', () => {
            const row = annotate();

            expect(row.hasUtilisationUnknownNote).toBe(true);
            expect(row.heuristicFlagDetails).toBeUndefined();
        });

        it.each([
            ['below MIN_TOTAL_PERCENT', { total_percent: 0.1 }],
            ['on a signpost', { op_type: OpType.SIGNPOST }],
            ['on a host op', { bound: BoundType.HOST }],
            ['on a missing row', { missing: true }],
        ])('gives no utilisation-unknown note %s', (_, overrides: Partial<TypedPerfTableRow>) => {
            expect(annotate(overrides).hasUtilisationUnknownNote).toBe(false);
        });

        it.each([2, 300, null])('gives no utilisation-unknown note for an ideal time of %s', (idealNs) => {
            expect(annotate({ pm_ideal_ns: idealNs }).hasUtilisationUnknownNote).toBe(false);
        });

        it('still flags a modelled ideal time however short', () => {
            expect(getFlags({ ...placeholder, pm_ideal_ns: 2 })).toContain(PerfHeuristicFlag.LOW_UTILISATION);
        });

        it('leaves the other flags alone, and still gives the note', () => {
            const row = annotate({ bound: BoundType.DRAM, cores: 8 });

            expect(row.heuristicFlags).toEqual([PerfHeuristicFlag.DRAM_BOUND, PerfHeuristicFlag.UNDERUTILISED_CORES]);
            expect(row.hasUtilisationUnknownNote).toBe(true);
        });
    });

    it('flags underutilised cores when core count is well below device max', () => {
        expect(getFlags({ cores: 8 })).toContain(PerfHeuristicFlag.UNDERUTILISED_CORES);
    });

    it('does not flag underutilised cores when enough cores are used', () => {
        expect(getFlags({ cores: 32 })).not.toContain(PerfHeuristicFlag.UNDERUTILISED_CORES);
    });

    it('flags recompute candidate on repeat hash with cache miss', () => {
        expect(
            getFlags({
                hash: 'abc123',
                isFirstHashOccurrence: false,
                cache_hit: false,
            }),
        ).toContain(PerfHeuristicFlag.RECOMPUTE_CANDIDATE);
    });

    it('does not flag recompute on first hash occurrence', () => {
        expect(
            getFlags({
                hash: 'abc123',
                isFirstHashOccurrence: true,
                cache_hit: false,
            }),
        ).not.toContain(PerfHeuristicFlag.RECOMPUTE_CANDIDATE);
    });

    it('does not flag recompute when cache hit is true', () => {
        expect(
            getFlags({
                hash: 'abc123',
                isFirstHashOccurrence: false,
                cache_hit: true,
            }),
        ).not.toContain(PerfHeuristicFlag.RECOMPUTE_CANDIDATE);
    });

    it('does not flag recompute when a repeat call recorded no cache result', () => {
        expect(
            getFlags({
                hash: 'abc123',
                isFirstHashOccurrence: false,
                cache_hit: null,
            }),
        ).not.toContain(PerfHeuristicFlag.RECOMPUTE_CANDIDATE);
    });

    it('returns no flags for host ops', () => {
        expect(getFlags({ bound: BoundType.HOST, cores: 1, total_percent: 10 })).toEqual([]);
    });

    it('returns no flags for signposts', () => {
        expect(getFlags({ op_type: OpType.SIGNPOST })).toEqual([]);
    });

    it('can flag both low utilisation and underutilised cores on the same row', () => {
        const flags = getFlags({
            pm_ideal_ns: 1000,
            device_time: 1000,
            cores: 8,
        });

        expect(flags).toContain(PerfHeuristicFlag.LOW_UTILISATION);
        expect(flags).toContain(PerfHeuristicFlag.UNDERUTILISED_CORES);
    });

    it('returns no flags for missing rows', () => {
        expect(getFlags({ missing: true, bound: BoundType.DRAM })).toEqual([]);
    });

    it('does not flag DRAM-bound for SLOW ops when FLOPS percent dominates', () => {
        expect(getFlags({ bound: BoundType.SLOW, dram_percent: 20, flops_percent: 80 })).not.toContain(
            PerfHeuristicFlag.DRAM_BOUND,
        );
    });

    it('does not flag recompute when hash is null', () => {
        expect(getFlags({ hash: null, isFirstHashOccurrence: false, cache_hit: false })).not.toContain(
            PerfHeuristicFlag.RECOMPUTE_CANDIDATE,
        );
    });

    it('returns new row objects with heuristicFlags and tooltip details', () => {
        const row = makeRow({ bound: BoundType.DRAM });
        const [annotated] = annotatePerfHeuristicFlags([row], MAX_CORES);

        expect(annotated).not.toBe(row);
        expect(annotated.heuristicFlags).toEqual([PerfHeuristicFlag.DRAM_BOUND]);
        expect(annotated.heuristicFlagDetails?.[PerfHeuristicFlag.DRAM_BOUND]).toBe('Bound: DRAM');
        expect(row.heuristicFlags).toBeUndefined();
    });

    it('annotates multi-flag rows with every detail key', () => {
        const row = makeRow({
            bound: BoundType.DRAM,
            pm_ideal_ns: 1000,
            device_time: 1000,
            cores: 8,
        });
        const [annotated] = annotatePerfHeuristicFlags([row], MAX_CORES);

        expect(annotated.heuristicFlags).toEqual([
            PerfHeuristicFlag.DRAM_BOUND,
            PerfHeuristicFlag.LOW_UTILISATION,
            PerfHeuristicFlag.UNDERUTILISED_CORES,
        ]);
        expect(annotated.heuristicFlagDetails?.[PerfHeuristicFlag.DRAM_BOUND]).toBe('Bound: DRAM');
        expect(annotated.heuristicFlagDetails?.[PerfHeuristicFlag.LOW_UTILISATION]).toMatch(
            /Performance-model utilisation:/,
        );
        expect(annotated.heuristicFlagDetails?.[PerfHeuristicFlag.UNDERUTILISED_CORES]).toBe('Cores: 8 / 64');
    });

    it('clears heuristicFlagDetails when a row has no flags', () => {
        const row = makeRow({
            bound: BoundType.DRAM,
            total_percent: 0.1,
            heuristicFlagDetails: { [PerfHeuristicFlag.DRAM_BOUND]: 'stale' },
        });
        const [annotated] = annotatePerfHeuristicFlags([row], MAX_CORES);

        expect(annotated.heuristicFlags).toEqual([]);
        expect(annotated.heuristicFlagDetails).toBeUndefined();
    });

    it('does not flag low utilisation or underutilised cores below MIN_TOTAL_PERCENT', () => {
        const flags = getFlags({
            total_percent: 0.1,
            pm_ideal_ns: 1000,
            device_time: 1000,
            cores: 8,
        });

        expect(flags).not.toContain(PerfHeuristicFlag.LOW_UTILISATION);
        expect(flags).not.toContain(PerfHeuristicFlag.UNDERUTILISED_CORES);
    });

    it('uses the supplied maxCores for underutilised-cores thresholds', () => {
        // 20/64 ≈ 0.31 is above the underutilised ratio; 20/130 ≈ 0.15 is below.
        expect(getFlags({ cores: 20 }, 64)).not.toContain(PerfHeuristicFlag.UNDERUTILISED_CORES);
        expect(getFlags({ cores: 20 }, 130)).toContain(PerfHeuristicFlag.UNDERUTILISED_CORES);
    });

    it('stores DRAM vs FLOPS detail for SLOW DRAM-bound rows', () => {
        const [annotated] = annotatePerfHeuristicFlags(
            [makeRow({ bound: BoundType.SLOW, dram_percent: 80, flops_percent: 20 })],
            MAX_CORES,
        );

        expect(annotated.heuristicFlagDetails?.[PerfHeuristicFlag.DRAM_BOUND]).toBe('DRAM 80% vs FLOPS 20%');
    });

    it('stores hash detail for recompute candidates', () => {
        const [annotated] = annotatePerfHeuristicFlags(
            [makeRow({ hash: 'abc123', isFirstHashOccurrence: false, cache_hit: false })],
            MAX_CORES,
        );

        expect(annotated.heuristicFlagDetails?.[PerfHeuristicFlag.RECOMPUTE_CANDIDATE]).toBe('Hash: abc123');
    });

    describe('low utilisation on ops tt-perf-report does not model', () => {
        const lowUtilisationRow = { pm_ideal_ns: 1000, device_time: 1000, cores: 64 };
        const getDetail = (boundAnalysis: BoundAnalysis | null) =>
            annotatePerfHeuristicFlags([makeRow({ ...lowUtilisationRow, bound_analysis: boundAnalysis })], MAX_CORES)[0]
                .heuristicFlagDetails?.[PerfHeuristicFlag.LOW_UTILISATION];

        it.each([BoundAnalysis.FULL, BoundAnalysis.FLOPS_ONLY, BoundAnalysis.NONE])(
            'still flags a %s op',
            (boundAnalysis) => {
                expect(getFlags({ ...lowUtilisationRow, bound_analysis: boundAnalysis })).toContain(
                    PerfHeuristicFlag.LOW_UTILISATION,
                );
            },
        );

        it('says the ideal time is less reliable on an unmodelled op', () => {
            expect(getDetail(BoundAnalysis.NONE)).toMatch(/^Performance-model utilisation: .+\. /);
            expect(getDetail(BoundAnalysis.NONE)).toContain(LOW_UTILISATION_UNMODELLED_NOTE);
        });

        it.each([BoundAnalysis.FULL, BoundAnalysis.FLOPS_ONLY])('adds no caveat to a %s op', (boundAnalysis) => {
            expect(getDetail(boundAnalysis)).not.toContain(LOW_UTILISATION_UNMODELLED_NOTE);
        });

        it('adds no caveat when the row says nothing about which model ran', () => {
            expect(getFlags({ ...lowUtilisationRow, bound_analysis: null })).toContain(
                PerfHeuristicFlag.LOW_UTILISATION,
            );
            expect(getDetail(null)).not.toContain(LOW_UTILISATION_UNMODELLED_NOTE);
        });
    });
});
