// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useCallback } from 'react';
import { useSetAtom } from 'jotai';
import { resetPerfChipFiltersAtom, selectedPerfRowIdAtom } from '../store/app';

/** Clears table selection and every PerfReport chip filter (see `resetPerfChipFiltersAtom`). */
export function useResetPerfTableSessionState() {
    const setSelectedPerfRowId = useSetAtom(selectedPerfRowIdAtom);
    const resetPerfChipFilters = useSetAtom(resetPerfChipFiltersAtom);

    return useCallback(() => {
        setSelectedPerfRowId(null);
        resetPerfChipFilters();
    }, [setSelectedPerfRowId, resetPerfChipFilters]);
}
