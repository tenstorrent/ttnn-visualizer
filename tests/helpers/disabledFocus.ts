// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { vi } from 'vitest';

/** Makes `focus()` skip a disabled control, as browsers do and jsdom doesn't; register with `beforeEach` to undo it. */
export function ignoreFocusOnDisabled() {
    const { focus } = HTMLElement.prototype;
    const spy = vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function focusUnlessDisabled(
        this: HTMLElement,
        options?: FocusOptions,
    ) {
        if (!this.matches(':disabled')) {
            focus.call(this, options);
        }
    });
    return () => spy.mockRestore();
}

/** What Chromium does a task after the focused control is disabled, and jsdom never does: focus falls to the page. */
export function dropFocusFromDisabled() {
    const focused = document.activeElement;
    if (!(focused instanceof HTMLElement) || !focused.matches(':disabled')) {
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
