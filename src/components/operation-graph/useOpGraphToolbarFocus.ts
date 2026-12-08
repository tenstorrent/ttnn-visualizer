// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { type MutableRefObject, type RefObject, useEffect, useLayoutEffect, useRef } from 'react';
import isFocusOnPage from '../../functions/isFocusOnPage';
import useForgetOnReaderMove from '../../hooks/useForgetOnReaderMove';

/** Two controls that each disable themselves once their job is done, which is when the other one has work. */
export type OpGraphToolbarPartners = readonly [RefObject<HTMLElement>, RefObject<HTMLElement>];

const isAvailableIn = (toolbar: HTMLElement, control: HTMLElement | null): control is HTMLElement =>
    control !== null && toolbar.contains(control) && !control.matches(':disabled');

const isDisabledIn = (toolbar: HTMLElement, control: EventTarget | null): control is HTMLElement =>
    control instanceof HTMLElement && toolbar.contains(control) && control.matches(':disabled');

// Once per spell of being disabled, so a late focusout can't revive a hold that was let go of or cancelled.
const holdOncePerSpell = (
    control: HTMLElement,
    heldFocusRef: MutableRefObject<HTMLElement | null>,
    disabledUnderFocusRef: MutableRefObject<HTMLElement | null>,
) => {
    if (disabledUnderFocusRef.current !== control) {
        disabledUnderFocusRef.current = control;
        heldFocusRef.current = control;
    }
};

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
    // The control disabled while it had focus, until it is enabled again.
    const disabledUnderFocusRef = useRef<HTMLElement | null>(null);

    // An engine that blurs a control as it is disabled does so mid-commit, where React dispatches no events.
    useEffect(() => {
        const toolbar = toolbarRef.current;
        if (toolbar === null) {
            return undefined;
        }
        const holdDroppedFocus = ({ target, relatedTarget }: FocusEvent) => {
            if (relatedTarget === null && isDisabledIn(toolbar, target)) {
                holdOncePerSpell(target, heldFocusRef, disabledUnderFocusRef);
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
        if (!isDisabledIn(toolbar, disabledUnderFocusRef.current)) {
            disabledUnderFocusRef.current = null;
        }
        const focused = document.activeElement;
        // Chromium takes focus off a disabled control after this commit, and Firefox may not at all.
        if (isDisabledIn(toolbar, focused)) {
            holdOncePerSpell(focused, heldFocusRef, disabledUnderFocusRef);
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

    useForgetOnReaderMove(heldFocusRef, isDisabled);
}
