// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { PerfTableRow } from '../model/PerfTable';
import { isCountableDeviceTime } from './durationBuckets';
import memoiseLatest from './memoiseLatest';

/**
 * @description The linked report's countable device time (µs), once per report rather than
 * per mount: Operation Details and the operations list divide by it.
 *
 * Held here rather than beside its hook so `dropReportCaches` can reset it without `useAPI`
 * importing the hook module, which imports `useAPI`. It holds the linked report's rows, so
 * a performance report switch must release it with the report's queries.
 */
const sumLinkedReportDeviceTimeUs = memoiseLatest((rows: PerfTableRow[]): number =>
    rows.reduce((total, row) => {
        const deviceTime = parseFloat(row.device_time);

        return isCountableDeviceTime(deviceTime) ? total + deviceTime : total;
    }, 0),
);

export default sumLinkedReportDeviceTimeUs;
