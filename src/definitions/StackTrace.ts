// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

export enum StackTraceLanguage {
    PYTHON = 'python',
    CPP = 'cpp',
}

export enum SourceFileStatus {
    Unknown = 'unknown',
    Unavailable = 'unavailable',
    Pending = 'pending',
    Available = 'available',
}

const SOURCE_FILE_AVAILABILITY_QUERY_KEY = 'get-source-file-availability';

// Leads every availability key, so one report's answers can be reset together.
export const getSourceFileAvailabilityReportKey = (reportPath: string | undefined) =>
    [SOURCE_FILE_AVAILABILITY_QUERY_KEY, reportPath] as const;

export enum StackSourceOrigin {
    Database = 'database',
    Path = 'path',
    Remapped = 'remapped',
}
