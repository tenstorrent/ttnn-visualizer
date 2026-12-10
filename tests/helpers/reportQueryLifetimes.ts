// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient } from '@tanstack/react-query';
import { onTestFinished } from 'vitest';
import { applyReportQueryLifetimes } from '../../src/functions/reportQueryLifetimes';

/** Applies the app's query lifetimes to a test's own client, undoing their query-cache subscription when the test ends. */
export const applyTestReportQueryLifetimes = (queryClient: QueryClient) => {
    onTestFinished(applyReportQueryLifetimes(queryClient));
};
