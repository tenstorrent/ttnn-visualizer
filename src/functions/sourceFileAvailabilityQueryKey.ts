// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { SOURCE_FILE_AVAILABILITY_QUERY_KEY } from '../definitions/ReportQueryKeys';
import { ReportLocation } from '../definitions/Reports';

/** Every filter one source file's availability answer is kept under. */
export interface SourceFileAvailabilityKeyParams {
    reportPath: string | undefined;
    instanceId: string;
    location: ReportLocation | null;
    filePath: string;
    sourceFileId: number | null;
}

/** Leads every availability key, so one report's answers can be reset together. */
export const getSourceFileAvailabilityReportKey = (reportPath: string | undefined) =>
    [SOURCE_FILE_AVAILABILITY_QUERY_KEY, reportPath] as const;

/** One file's full availability key, led by its report's key so `resetMemoryReportReads` clears it. */
export const getSourceFileAvailabilityQueryKey = ({
    reportPath,
    instanceId,
    location,
    filePath,
    sourceFileId,
}: SourceFileAvailabilityKeyParams) =>
    [...getSourceFileAvailabilityReportKey(reportPath), instanceId, location, filePath, sourceFileId] as const;
