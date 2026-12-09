// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { HardwareCounterDeviceScope, getHardwareCounterDeviceScope } from '../src/definitions/HardwareCounters';

describe('getHardwareCounterDeviceScope', () => {
    it.each([true, false])('reads a single-device report as one device, merged or not (merged: %s)', (mergeDevices) => {
        expect(getHardwareCounterDeviceScope({ isMultiDevice: false, mergeDevices })).toBe(
            HardwareCounterDeviceScope.SINGLE_DEVICE,
        );
    });

    it("reads a merged row of a report of several devices as the merge's pick", () => {
        expect(getHardwareCounterDeviceScope({ isMultiDevice: true, mergeDevices: true })).toBe(
            HardwareCounterDeviceScope.MERGED_DEVICES,
        );
    });

    it("reads an unmerged row of a report of several devices as its own device's", () => {
        expect(getHardwareCounterDeviceScope({ isMultiDevice: true, mergeDevices: false })).toBe(
            HardwareCounterDeviceScope.OWN_DEVICE,
        );
    });
});
