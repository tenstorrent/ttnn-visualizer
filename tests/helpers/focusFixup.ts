// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { vi } from 'vitest';

const isUnfocusable = (element: Element) => element.matches(':disabled') || element.closest('[inert]') !== null;

/** `focus()` skips inert elements and disabled ones jsdom would focus for a `tabindex`; register with `beforeEach`. */
export function ignoreFocusOnUnfocusable() {
    const { focus } = HTMLElement.prototype;
    const spy = vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function focusUnlessUnfocusable(
        this: HTMLElement,
        options?: FocusOptions,
    ) {
        if (!isUnfocusable(this)) {
            focus.call(this, options);
        }
    });
    return () => spy.mockRestore();
}

/** What Chromium does shortly after the focused element is disabled or goes inert, and jsdom never does. */
export function dropFocusFromUnfocusable() {
    const focused = document.activeElement;
    if (!(focused instanceof HTMLElement) || !isUnfocusable(focused)) {
        return;
    }
    // jsdom's `blur()` skips what it can't focus, which a disabled input is unless it has a `tabindex`.
    const tabIndex = focused.getAttribute('tabindex');
    focused.setAttribute('tabindex', '-1');
    focused.blur();
    if (tabIndex === null) {
        focused.removeAttribute('tabindex');
    } else {
        focused.setAttribute('tabindex', tabIndex);
    }
}

const onDisabledWhileFocused = (moveFocus: () => void) => {
    const { setAttribute } = Element.prototype;
    const spy = vi.spyOn(Element.prototype, 'setAttribute').mockImplementation(function setThenMoveFocus(
        this: Element,
        name: string,
        value: string,
    ) {
        setAttribute.call(this, name, value);
        if (name === 'disabled' && this === document.activeElement) {
            moveFocus();
        }
    });
    return () => spy.mockRestore();
};

/** Drops focus the moment `disabled` is set, as an engine that blurs synchronously does; register with `beforeEach`. */
export function dropFocusAsDisabled() {
    return onDisabledWhileFocused(dropFocusFromUnfocusable);
}

/** Moves focus to `to` the moment `disabled` is set, mid-commit; returns the restore. */
export function moveFocusAsDisabled(to: HTMLElement) {
    return onDisabledWhileFocused(() => to.focus());
}
