// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { vi } from 'vitest';

/**
 * jsdom has no `inert`. Makes `focus()` ignore a node inside `[inert]`, as Chromium does, and returns the
 * restore, so `beforeEach(ignoreFocusOnInert)` undoes it after each test.
 * Register it only that way: called inline, nothing restores the spy and it leaks into later tests.
 */
export function ignoreFocusOnInert() {
    const { focus } = HTMLElement.prototype;
    const spy = vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function focusUnlessInert(
        this: HTMLElement,
        options?: FocusOptions,
    ) {
        if (this.closest('[inert]') === null) {
            focus.call(this, options);
        }
    });
    return () => spy.mockRestore();
}

/** What Chromium does a frame or two after a focused node goes inert: focus falls to the page. */
export function dropFocusFromInert() {
    const focused = document.activeElement;
    if (focused instanceof HTMLElement && focused.closest('[inert]') !== null) {
        focused.blur();
    }
}
