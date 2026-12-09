// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Button, ButtonVariant, Icon, Size } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { HARDWARE_COUNTER_TRIGGER_TITLE, getHardwareCounterDeviceScope } from '../../definitions/HardwareCounters';
import { TEST_IDS } from '../../definitions/TestIds';
import HardwareCounterPopover from '../HardwareCounterPopover';

const TRIGGER_LABEL = 'Counters';

interface DeviceOperationCountersProps {
    perfId: number | null;
    isMultiDevice?: boolean;
}

/** Opens the operation's hardware counter panel, fetched on first open. */
const DeviceOperationCounters = ({ perfId, isMultiDevice = false }: DeviceOperationCountersProps) => {
    if (perfId === null) {
        return null;
    }

    return (
        <HardwareCounterPopover
            perfId={perfId}
            // Operation details reads the linked report, whose rows always merge devices.
            deviceScope={getHardwareCounterDeviceScope({ isMultiDevice, mergeDevices: true })}
        >
            <Button
                icon={
                    <Icon
                        icon={IconNames.DASHBOARD}
                        size={12}
                    />
                }
                size={Size.SMALL}
                variant={ButtonVariant.OUTLINED}
                title={HARDWARE_COUNTER_TRIGGER_TITLE}
                data-testid={TEST_IDS.HARDWARE_COUNTER_TRIGGER}
            >
                {TRIGGER_LABEL}
            </Button>
        </HardwareCounterPopover>
    );
};

export default DeviceOperationCounters;
