// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { IconNames } from '@blueprintjs/icons';
import { memo, useContext } from 'react';
import OpGraphNodeExpander from './OpGraphNodeExpander';
import { OpGraphExpansionContext, OpGraphLoadingOperationsContext } from './opGraphExpansionContext';

interface OpGraphDeviceOpExpanderProps {
    operationId: number;
    count: number;
    isExpanded: boolean;
}

const OpGraphDeviceOpExpander = memo(({ operationId, count, isExpanded }: OpGraphDeviceOpExpanderProps) => {
    const toggleExpansion = useContext(OpGraphExpansionContext);
    // Expanded, but drawn collapsed until its detail lands. A click meanwhile does nothing,
    // rather than cancelling an expand the chip gave no sign of. #2460
    const loadingOperationIds = useContext(OpGraphLoadingOperationsContext);
    const isLoading = !isExpanded && loadingOperationIds.has(operationId);

    let action = `Show ${count} device operations`;
    if (isExpanded) {
        action = 'Hide device operations';
    } else if (isLoading) {
        action = `Loading ${count} device operations`;
    }

    return (
        <OpGraphNodeExpander
            // Also the accessible name: `title` only supplies one when the element
            // has no content, and the count is content — so without this the button
            // announced as the bare number.
            action={action}
            count={count}
            isExpanded={isExpanded}
            isBusy={isLoading}
            onToggle={(options) => {
                if (!isLoading) {
                    toggleExpansion(operationId, options);
                }
            }}
            // A chevron would read as a folded block; the cube marks device
            // operations, as in the details view and the L1 plots. #2210
            icon={isExpanded ? IconNames.CUBE_REMOVE : IconNames.CUBE_ADD}
        />
    );
});

OpGraphDeviceOpExpander.displayName = 'OpGraphDeviceOpExpander';

export default OpGraphDeviceOpExpander;
