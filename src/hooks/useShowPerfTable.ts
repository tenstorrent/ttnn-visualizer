// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useCallback } from 'react';
import { useSetAtom } from 'jotai';
import { PerfTabIds } from '../definitions/Performance';
import { perfSelectedTabAtom } from '../store/app';

/** Blueprint marks each tab title with its id; the tab titles stay mounted whichever panel shows. */
const TABLE_TAB_SELECTOR = `[role="tab"][data-tab-id="${PerfTabIds.TABLE}"]`;

/**
 * Shared tail of every chart-driven prefilter: show the table the filter was just applied to.
 *
 * Switching tabs unmounts the Charts panel and the control that triggered the switch with it, which
 * would leave keyboard and screen reader users with focus on nothing. Focus moves to the Table tab
 * instead: it names where the user landed, and the table panel follows it in tab order. Filters that
 * stay on the Charts tab never call this, so they keep focus on their control.
 */
export function useShowPerfTable() {
    const setTab = useSetAtom(perfSelectedTabAtom);

    return useCallback(() => {
        setTab(PerfTabIds.TABLE);
        window.requestAnimationFrame(() => {
            document.querySelector<HTMLElement>(TABLE_TAB_SELECTOR)?.focus({ preventScroll: true });
            // Charts tab content (especially Operation Types) sits far down the page
            // Preserving scroll position across tab swap would land the table view mid-page
            window.scrollTo({ top: 0, left: 0 });
        });
    }, [setTab]);
}
