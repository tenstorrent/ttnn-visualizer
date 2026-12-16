// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Icon, IconName } from '@blueprintjs/core';
import { type KeyboardEvent as ReactKeyboardEvent, type MouseEvent as ReactMouseEvent, memo } from 'react';
import type { OpGraphToggleOptions } from './opGraphExpansionContext';
import { EXPANDER_CLASS, EXPANDER_ICON_SIZE } from './opGraphTypes';

interface OpGraphNodeExpanderProps {
    /** Title and accessible name; the two toggles word it differently. */
    action: string;
    count: number;
    isExpanded: boolean;
    onToggle: (options: OpGraphToggleOptions) => void;
    /** Replaces the fold chevron, for a chip that opens something other than a folded block. */
    icon?: IconName;
    /** What it opens is still being fetched. */
    isBusy?: boolean;
}

/**
 * @description The count chip on a node that opens into something — device
 * operations, or a folded block's members. Presentational: the callers own the
 * wording and the context toggle, and may replace the default chevron. They were
 * otherwise identical down to the comments, so a fix to the mousedown behaviour
 * had to land twice or one comment started lying.
 */
const OpGraphNodeExpander = memo(
    ({ action, count, isExpanded, onToggle, icon, isBusy = false }: OpGraphNodeExpanderProps) => {
        // React Flow reads selection off `mousedown`, so without this the expander
        // would also select the operation and start the centring tween that goes with
        // it — the graph would jump before it expanded. Structural navigation and
        // selection stay separate gestures.
        const handleMouseDown = (event: ReactMouseEvent) => event.stopPropagation();

        // React Flow's node also selects on Enter or Space from any child that isn't a form field.
        const handleKeyDown = (event: ReactKeyboardEvent) => {
            if (event.key === 'Enter' || event.key === ' ') {
                event.stopPropagation();
            }
        };

        const handleClick = (event: ReactMouseEvent) => {
            event.stopPropagation();
            // A click with no pointer behind it reports a `detail` of 0.
            onToggle({ fromKeyboard: event.detail === 0 });
        };

        return (
            <button
                type='button'
                // `nodrag`/`nopan` keep the button from doubling as a drag or pan surface.
                className={`${EXPANDER_CLASS} nodrag nopan${isBusy ? ` ${EXPANDER_CLASS}--loading` : ''}`}
                title={action}
                aria-label={action}
                aria-expanded={isExpanded}
                aria-busy={isBusy || undefined}
                // Focusable still, so a keyboard user keeps their place, but marked as doing
                // nothing: its owner ignores a toggle while it is busy. #2460
                aria-disabled={isBusy || undefined}
                onMouseDown={handleMouseDown}
                onKeyDown={handleKeyDown}
                onClick={handleClick}
            >
                {icon ? (
                    <Icon
                        icon={icon}
                        size={EXPANDER_ICON_SIZE}
                    />
                ) : (
                    // Down opens, up closes — a chevron that only reported the current
                    // state read as "expand further". Same glyph, rotated: `▴` sits
                    // high in the em-box and the count looks dropped beside it.
                    <span
                        aria-hidden='true'
                        className='op-graph-node-expander-icon'
                    >
                        ▾
                    </span>
                )}
                {count}
            </button>
        );
    },
);

OpGraphNodeExpander.displayName = 'OpGraphNodeExpander';

export default OpGraphNodeExpander;
