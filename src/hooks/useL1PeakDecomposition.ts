// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import { useAtomValue } from 'jotai';
import { L1PeakStatus } from '../definitions/L1PeakDecomposition';
import { L1PeakDecompositionState } from '../model/L1PeakDecomposition';
import { activeProfilerReportAtom } from '../store/app';
import { useL1Peak } from './useAPI';

/**
 * The run's per-operation L1 peak decomposition, as the Peak composition tab draws it.
 *
 * `GET /api/l1-peak` replays the captured graphs on the server, with the agent's port of
 * `buildL1PeakDecomposition`, against the same buffer snapshots and device the app read. So
 * the tab downloads no captured graph. A report without a devices row has no bank count or
 * L1 size to replay against, and the server refuses it, which reads as ERROR. #2460
 */
export const useL1PeakDecomposition = (): L1PeakDecompositionState => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const { data, error, isLoading } = useL1Peak();

    return useMemo(() => {
        const empty = { data: null, error: null, unattributableStaleAddressCount: 0 };

        if (activeProfilerReport === null) {
            return { status: L1PeakStatus.UNAVAILABLE, ...empty };
        }
        if (error) {
            return { status: L1PeakStatus.ERROR, ...empty, error };
        }
        if (isLoading || data === undefined) {
            return { status: L1PeakStatus.LOADING, ...empty };
        }

        return {
            status: L1PeakStatus.READY,
            data,
            error: null,
            unattributableStaleAddressCount: data.unattributableStaleAddressCount,
        };
    }, [activeProfilerReport, data, error, isLoading]);
};
