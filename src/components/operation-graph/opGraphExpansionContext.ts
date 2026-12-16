// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { createContext } from 'react';

export interface OpGraphToggleOptions {
    /** Enter, Space or assistive tech rather than a pointer: focus follows the node the toggle produces. */
    fromKeyboard?: boolean;
}

export interface OpGraphBlockToggleOptions extends OpGraphToggleOptions {
    /** The member a caller unrolls toward, revealed instead of the whole block. */
    revealOperationId?: number;
}

export type OpGraphToggle<Id> = (id: Id, options?: OpGraphToggleOptions) => void;

/**
 * Node types are registered once at module scope and node `data` is built in the
 * layout worker, so neither can carry a callback. Context is how a node reaches
 * the view that owns expansion state without breaking either constraint.
 *
 * The default is inert rather than throwing: a node rendered outside the provider
 * is a wiring mistake, not a reason to blank the canvas.
 */
export const OpGraphExpansionContext = createContext<OpGraphToggle<number>>(() => {});

export const OpGraphBlockExpansionContext = createContext<OpGraphToggle<string>>(() => {});

/**
 * The operations whose device operations are expanded but still being fetched, so their
 * expander can say so: nothing else on the node changes until the detail lands. #2460
 */
export const OpGraphLoadingOperationsContext = createContext<ReadonlySet<number>>(new Set());
