// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/** Whether keyboard focus is on no control at all, which is where it lands when the one holding it goes away. */
export default function isFocusOnPage(): boolean {
    return document.activeElement === null || document.activeElement === document.body;
}
