// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { type ReactNode, useState } from 'react';
import { Popover, PopoverInteractionKind, type PopperModifierOverrides } from '@blueprintjs/core';
import { DrilldownTarget } from '../definitions/EventLogEvent';
import { HardwareCounterDeviceScope } from '../definitions/HardwareCounters';
import { LoadingSpinnerSizes } from '../definitions/LoadingSpinner';
import { BELOW_TRIGGER, fitPopoverToWindow } from '../functions/fitPopoverToWindow';
import getResponseError from '../functions/getResponseError';
import { recordDrilldownOpened } from '../functions/surfaceEvents';
import { useOperationHardwareCounters } from '../hooks/useAPI';
import LoadingSpinner from './LoadingSpinner';
import HardwareCounterPanel from './operation-details/HardwareCounterPanel';

const LOAD_FAILED = 'Hardware counters could not be loaded.';

// fitPopoverToWindow picks the side; flip would only pick again by its own rule, for the modifier to undo.
const POPOVER_MODIFIERS: PopperModifierOverrides = { flip: { enabled: false } };
const POPOVER_CUSTOM_MODIFIERS = [fitPopoverToWindow];

interface HardwareCounterPanelLoaderProps {
    perfId: number;
    deviceScope: HardwareCounterDeviceScope;
}

const HardwareCounterPanelLoader = ({ perfId, deviceScope }: HardwareCounterPanelLoaderProps) => {
    const { data, error, isLoading } = useOperationHardwareCounters(perfId);

    if (isLoading) {
        return (
            <div className='hardware-counter-panel'>
                <LoadingSpinner size={LoadingSpinnerSizes.SMALL} />
            </div>
        );
    }

    if (error || !data) {
        return <div className='hardware-counter-panel'>{getResponseError(error, LOAD_FAILED)}</div>;
    }

    return (
        <HardwareCounterPanel
            counters={data}
            deviceScope={deviceScope}
        />
    );
};

interface HardwareCounterPopoverProps {
    perfId: number;
    deviceScope: HardwareCounterDeviceScope;
    onOpenChange?: (isOpen: boolean) => void;
    /** The trigger, which opens the panel on a click. */
    children: ReactNode;
}

/** Opens one performance row's hardware counter panel from its trigger, fetched on first open. */
const HardwareCounterPopover = ({ perfId, deviceScope, onOpenChange, children }: HardwareCounterPopoverProps) => {
    const [isOpen, setIsOpen] = useState(false);

    const handleInteraction = (nextIsOpen: boolean) => {
        if (nextIsOpen && !isOpen) {
            recordDrilldownOpened(DrilldownTarget.HARDWARE_COUNTERS);
        }

        if (nextIsOpen !== isOpen) {
            onOpenChange?.(nextIsOpen);
        }

        setIsOpen(nextIsOpen);
    };

    return (
        <Popover
            content={
                <HardwareCounterPanelLoader
                    perfId={perfId}
                    deviceScope={deviceScope}
                />
            }
            interactionKind={PopoverInteractionKind.CLICK}
            isOpen={isOpen}
            onInteraction={handleInteraction}
            placement={BELOW_TRIGGER}
            modifiers={POPOVER_MODIFIERS}
            modifiersCustom={POPOVER_CUSTOM_MODIFIERS}
            popoverClassName='hardware-counter-popover'
        >
            {children}
        </Popover>
    );
};

export default HardwareCounterPopover;
