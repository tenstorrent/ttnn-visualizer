// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { TypedPerfTableRow } from '../model/PerfTable';
import { finiteOrZero } from './math';

export interface OpCodeRowGroup {
    count: number;
    deviceTime: number;
}

export interface PerfRowsByOpCode {
    /** Keyed by raw op code, in order of first appearance. Rows with no op code are left out. */
    byOpCode: Map<string, OpCodeRowGroup>;
    /** Device time over every row, including those with no op code, so shares sum as the table's do. */
    totalDeviceTime: number;
}

/**
 * Groups rows by raw op code in one pass, for the charts that plot a value per op code. Filtering
 * the rows once per op code instead costs op codes × rows, about 0.9 s at 80k rows × 108 op codes
 * (#2331). A missing or non-finite device time counts as zero.
 */
export function groupPerfRowsByOpCode(rows: readonly TypedPerfTableRow[]): PerfRowsByOpCode {
    const byOpCode = new Map<string, OpCodeRowGroup>();
    let totalDeviceTime = 0;

    for (const row of rows) {
        const deviceTime = finiteOrZero(row.device_time);
        const { raw_op_code: rawOpCode } = row;
        totalDeviceTime += deviceTime;

        // The type says string, but rows reach here from parsed CSV and can carry no op code.
        if (rawOpCode != null && rawOpCode !== '') {
            const group = byOpCode.get(rawOpCode);

            if (group) {
                group.count += 1;
                group.deviceTime += deviceTime;
            } else {
                byOpCode.set(rawOpCode, { count: 1, deviceTime });
            }
        }
    }

    return { byOpCode, totalDeviceTime };
}
