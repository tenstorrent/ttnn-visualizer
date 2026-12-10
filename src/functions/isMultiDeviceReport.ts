// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import type { PerformanceReportResponse } from '../hooks/useAPI';

/** Whether a performance report's CSV names several devices, so that each of its rows is one device's. */
const isMultiDeviceReport = (report: Pick<PerformanceReportResponse, 'device_count'> | undefined): boolean =>
    (report?.device_count ?? 0) > 1;

export default isMultiDeviceReport;
