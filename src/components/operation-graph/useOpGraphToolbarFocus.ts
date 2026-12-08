// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { type RefObject, useEffect, useLayoutEffect, useRef } from 'react';
import isFocusOnPage from '../../functions/isFocusOnPage';

/** Two controls that each disable themselves once their job is done, which is when the other one has work. */
export type OpGraphToolbarPartners = readonly [RefObject<HTMLElement>, RefObject<HTMLElement>];

const isAvailableIn = (toolbar: HTMLElement, control: HTMLElement | null): control is HTMLElement =>
    control !== null && toolbar.contains(control) && !control.matches(':disabled');

const getPartnerOf = (control: HTMLElement, partners: readonly OpGraphToolbarPartners[]): HTMLElement | null => {
    for (const [first, second] of partners) {
        if (first.current === control) {
            return second.current;
        }
        if (second.current === control) {
            return first.current;
        }
    }
    return null;
};

/** Keeps keyboard focus in the toolbar when the control holding it is disabled, which drops it on the page. #2466 */
export function useOpGraphToolbarFocus(
    toolbarRef: RefObject<HTMLElement>,
    partners: readonly OpGraphToolbarPartners[],
    isDisabled: boolean,
): void {
    const heldFocusRef = useRef<HTMLElement | null>(null);

    // An engine that blurs a control as it is disabled does so mid-commit, where React dispatches no events.
    useEffect(() => {
        const toolbar = toolbarRef.current;
        if (toolbar === null) {
            return undefined;
        }
        const holdDroppedFocus = ({ target, relatedTarget }: FocusEvent) => {
            if (relatedTarget === null && target instanceof HTMLElement && target.matches(':disabled')) {
                heldFocusRef.current = target;
            }
        };
        toolbar.addEventListener('focusout', holdDroppedFocus);
        return () => toolbar.removeEventListener('focusout', holdDroppedFocus);
    }, [toolbarRef]);

    // No dependencies: any prop can disable the focused control.
    useLayoutEffect(() => {
        const toolbar = toolbarRef.current;
        if (toolbar === null) {
            return;
        }
        const focused = document.activeElement;
        // Chromium takes focus off a disabled control after this commit, and Firefox may not at all.
        if (focused instanceof HTMLElement && toolbar.contains(focused) && focused.matches(':disabled')) {
            heldFocusRef.current = focused;
        }
        const held = heldFocusRef.current;
        if (held === null) {
            return;
        }
        const partner = getPartnerOf(held, partners);
        let target: HTMLElement | null = null;
        if (isAvailableIn(toolbar, held)) {
            target = held;
        } else if (isAvailableIn(toolbar, partner)) {
            target = partner;
        }
        if (target === null) {
            // A build gives the control back when it lands; with none running, nothing will.
            if (!isDisabled) {
                heldFocusRef.current = null;
            }
            return;
        }
        heldFocusRef.current = null;
        if (document.activeElement === held || isFocusOnPage()) {
            target.focus({ preventScroll: true });
        }
    });

    // A click or a focus move during the build means the reader moved on, even if focus is on the page when it lands.
    useEffect(() => {
        if (!isDisabled) {
            return undefined;
        }
        const forgetHeldFocus = () => {
            heldFocusRef.current = null;
        };
        document.addEventListener('pointerdown', forgetHeldFocus, true);
        document.addEventListener('focusin', forgetHeldFocus, true);
        return () => {
            document.removeEventListener('pointerdown', forgetHeldFocus, true);
            document.removeEventListener('focusin', forgetHeldFocus, true);
        };
    }, [isDisabled]);
}
