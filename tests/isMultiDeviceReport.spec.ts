// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import isMultiDeviceReport from '../src/functions/isMultiDeviceReport';

describe('isMultiDeviceReport', () => {
    it.each([
        { case: 'no report yet', report: undefined },
        { case: 'no device count', report: {} },
        { case: 'a null device count', report: { device_count: null } },
        { case: 'no devices', report: { device_count: 0 } },
        { case: 'one device', report: { device_count: 1 } },
    ])('reads $case as one device', ({ report }) => {
        expect(isMultiDeviceReport(report)).toBe(false);
    });

    it('reads two devices or more as several', () => {
        expect(isMultiDeviceReport({ device_count: 2 })).toBe(true);
        expect(isMultiDeviceReport({ device_count: 8 })).toBe(true);
    });
});
