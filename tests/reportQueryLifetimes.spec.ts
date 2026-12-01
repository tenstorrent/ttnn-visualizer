// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient } from '@tanstack/react-query';
import { describe, expect, it } from 'vitest';
import {
    WHOLE_REPORT_GC_TIME_MS,
    WHOLE_REPORT_QUERY_KEYS,
    applyReportQueryLifetimes,
} from '../src/functions/reportQueryLifetimes';
import {
    BUFFERS_BY_OPERATION_QUERY_KEY,
    DEVICES_QUERY_KEY,
    DEVICE_META_QUERY_KEY,
    PERFORMANCE_REPORT_QUERY_KEY,
} from '../src/definitions/ReportQueryKeys';

describe('applyReportQueryLifetimes', () => {
    it('releases a whole report 30 seconds after nothing reads it', () => {
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        expect(WHOLE_REPORT_GC_TIME_MS).toBe(30_000);
        for (const key of WHOLE_REPORT_QUERY_KEYS) {
            expect(queryClient.getQueryDefaults([key]).gcTime).toBe(WHOLE_REPORT_GC_TIME_MS);
        }
    });

    it('applies to every entry under a whole-report key, whatever follows the name', () => {
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        expect(queryClient.getQueryDefaults([PERFORMANCE_REPORT_QUERY_KEY, 'instance', 'local', 'run']).gcTime).toBe(
            WHOLE_REPORT_GC_TIME_MS,
        );
        expect(queryClient.getQueryDefaults([BUFFERS_BY_OPERATION_QUERY_KEY, 'L1', '/reports/r']).gcTime).toBe(
            WHOLE_REPORT_GC_TIME_MS,
        );
    });

    it('leaves small report queries on the default lifetime', () => {
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        expect(queryClient.getQueryDefaults([DEVICE_META_QUERY_KEY]).gcTime).toBeUndefined();
        expect(queryClient.getQueryDefaults([DEVICES_QUERY_KEY]).gcTime).toBeUndefined();
    });
});
