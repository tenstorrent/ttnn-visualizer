// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useCallback } from 'react';
import { useSetAtom } from 'jotai';
import { Classes } from '@blueprintjs/core';
import { PerfTabIds } from '../definitions/Performance';
import { perfSelectedTabAtom } from '../store/app';

/** Blueprint marks each tab title with its id; the tab titles stay mounted whichever panel shows. */
const getTabTitle = (tabId: PerfTabIds): HTMLElement | null =>
    document.querySelector<HTMLElement>(`[role="tab"][data-tab-id="${tabId}"]`);

/**
 * Whether focus sits in a control the tab switch is about to unmount: one in the Charts panel, or in
 * a popover a chart's op code picker opened, which Blueprint portals out of the panel to the body.
 */
const isFocusInChartsPanel = (): boolean => {
    const { activeElement } = document;
    const panelId = getTabTitle(PerfTabIds.CHARTS)?.getAttribute('aria-controls');
    const panel = panelId ? document.getElementById(panelId) : null;

    return Boolean(panel?.contains(activeElement) || activeElement?.closest(`.${Classes.PORTAL}`));
};

/**
 * Shared tail of every chart-driven prefilter: show the table the filter was just applied to.
 *
 * Switching tabs unmounts the Charts panel, so a control there that triggered the switch takes focus
 * with it, leaving keyboard and screen reader users on nothing. Only then does focus move, to the
 * Table tab: it names where the user landed, and the table panel follows it in tab order. A plot,
 * slice or annotation click takes no focus, so its focus is left where it was. A pointer pick from
 * an op code picker (whose query input takes focus) or, in some browsers, a click on a bucket button
 * does focus a control in the panel, so those move focus too; no ring shows for it after a pointer
 * action. Filters that stay on the Charts tab never call this and keep focus on their control.
 */
export function useShowPerfTable() {
    const setTab = useSetAtom(perfSelectedTabAtom);

    return useCallback(() => {
        // Read before the switch: once the panel unmounts, focus has already fallen to the body.
        const shouldMoveFocus = isFocusInChartsPanel();

        setTab(PerfTabIds.TABLE);
        window.requestAnimationFrame(() => {
            if (shouldMoveFocus) {
                getTabTitle(PerfTabIds.TABLE)?.focus({ preventScroll: true });
            }
            // Charts tab content (especially Operation Types) sits far down the page
            // Preserving scroll position across tab swap would land the table view mid-page
            window.scrollTo({ top: 0, left: 0 });
        });
    }, [setTab]);
}
