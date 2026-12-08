// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Fragment, type MouseEvent, type ReactNode, useState } from 'react';
import {
    Button,
    ButtonVariant,
    Classes,
    Dialog,
    DialogBody,
    Icon,
    Popover,
    PopoverInteractionKind,
    type PopperModifierOverrides,
    Size,
    Tab,
    Tabs,
} from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import classNames from 'classnames';
import { DrilldownTarget } from '../../definitions/EventLogEvent';
import {
    HARDWARE_COUNTER_ABSENCE_LABELS,
    HARDWARE_COUNTER_FAMILY_LABELS,
    HARDWARE_COUNTER_TRIGGER_TITLE,
    HARDWARE_COUNTER_UNIT_LABELS,
    HardwareCounterAbsence,
    HardwareCounterDeviceScope,
    HardwareCounterMeasure,
    HardwareCounterTab,
    getHardwareCounterCaptureAdvice,
} from '../../definitions/HardwareCounters';
import { LoadingSpinnerSizes } from '../../definitions/LoadingSpinner';
import { TEST_IDS } from '../../definitions/TestIds';
import { BELOW_TRIGGER, fitPopoverToWindow } from '../../functions/fitPopoverToWindow';
import getResponseError from '../../functions/getResponseError';
import { formatHardwareCounterValue, getMissingReason } from '../../functions/hardwareCounters';
import { clampPercent, formatPercentage } from '../../functions/math';
import { recordDrilldownOpened } from '../../functions/surfaceEvents';
import { useOperationHardwareCounters } from '../../hooks/useAPI';
import {
    HardwareCounterFamilyReading,
    HardwareCounterReading,
    HardwareCounterUnitReading,
    OperationHardwareCounters,
} from '../../model/HardwareCounters';
import LoadingSpinner from '../LoadingSpinner';
import DeviceOperationStalls from './DeviceOperationStalls';
import MissingValue from './MissingValue';
import 'styles/components/DeviceOperationUtilization.scss';

const MODEL_DECIMALS = 1;

const TRIGGER_LABEL = 'Counters';
const PANEL_TITLE = 'Hardware counters';
const TABS_ID = 'hardware-counter-tabs';
const UTILIZATION_TAB_TITLE = 'Utilization';
const STALLS_TAB_TITLE = 'Stalls';
const READ_OVER_KERNEL = 'read once over the kernel';
// tt-perf-report's `merge_device_rows`, which keeps one device's row for each operation.
const MERGED_DEVICES_CAPTION =
    "The report merges an operation's devices into one row: the device with the longest kernel duration, or the " +
    'lowest-numbered device for an all-gather, reduce-scatter or all-reduce.';
const NO_COMPUTE_KERNEL =
    'No counters for this operation: it has no compute kernel, and tt-metal reads counters only while one runs.';
const NOT_RECORDED = 'No counters were recorded for this operation.';
const NO_VALUE_REASON = HARDWARE_COUNTER_ABSENCE_LABELS[HardwareCounterAbsence.NO_VALUE];
const NOT_CAPTURED_LABEL = HARDWARE_COUNTER_ABSENCE_LABELS[HardwareCounterAbsence.NOT_CAPTURED];
const NO_REPORT_COUNTERS = 'This performance report has no hardware counters.';
const FULL_GRID_LABEL = 'Full grid, idle cores counted';
const MODEL_TITLE = 'Performance model';
const MODEL_CAPTION = 'Modelled compute time over the measured kernel time: an estimate, not a hardware counter.';
const NOT_MODELLED = 'not modelled for this operation';
const ALL_COUNTERS_LABEL = 'All counters';
const ALL_COUNTERS_TITLE = 'All hardware counters';
const LOAD_FAILED = 'Hardware counters could not be loaded.';
const STAT_COLUMNS: { heading: string; read: (reading: HardwareCounterReading) => number | null }[] = [
    { heading: 'Min', read: (reading) => reading.min },
    { heading: 'Median', read: (reading) => reading.median },
    { heading: 'Max', read: (reading) => reading.max },
    { heading: 'Avg', read: (reading) => reading.avg },
];
const STAT_HEADINGS = STAT_COLUMNS.map(({ heading }) => heading);
const STAT_LIST = `${STAT_HEADINGS.slice(0, -1).join(', ')} and ${STAT_HEADINGS.at(-1)}`;

// fitPopoverToWindow picks the side; flip would only pick again by its own rule, for the modifier to undo.
const POPOVER_MODIFIERS: PopperModifierOverrides = { flip: { enabled: false } };
const POPOVER_CUSTOM_MODIFIERS = [fitPopoverToWindow];
// Once the dialog has closed on this press, the popover would take it as an outside click and close too.
const DIALOG_BACKDROP_PROPS = { onMouseDown: (event: MouseEvent) => event.stopPropagation() };

const formatStat = (value: number | null, reading: HardwareCounterReading): string =>
    value === null ? '' : formatHardwareCounterValue(value, reading.measure);

const getAbsenceLabel = (reading: HardwareCounterReading): string =>
    HARDWARE_COUNTER_ABSENCE_LABELS[reading.absence ?? HardwareCounterAbsence.NO_VALUE];

const getAbsenceReason = (reading: HardwareCounterReading): string =>
    getMissingReason(getAbsenceLabel(reading), reading.fill_hint);

const describeCores = (deviceId: number | null): string =>
    `${deviceId === null ? 'the cores' : `the cores of device ${deviceId}`} that ran the operation's compute kernel`;

const getDeviceSuffix = (deviceId: number): string => ` · Device ${deviceId}`;

const getPanelCaption = (deviceId: number | null, deviceScope: HardwareCounterDeviceScope): string => {
    const caption = `Each bar is the unit's average utilization across ${describeCores(deviceId)}, with the Min–Max range across those cores, ${READ_OVER_KERNEL}.`;

    return deviceId !== null && deviceScope === HardwareCounterDeviceScope.MERGED_DEVICES
        ? `${caption} ${MERGED_DEVICES_CAPTION}`
        : caption;
};

const getAllCountersCaption = (deviceId: number | null): string =>
    `${STAT_LIST} are taken across ${describeCores(deviceId)}, ${READ_OVER_KERNEL}.`;

interface AbsenceProps {
    reading: HardwareCounterReading;
    className: string;
}

// Takes a unit's bar's place, so it is an image named like the bar, with what fills the unit.
const Absence = ({ reading, className }: AbsenceProps) => (
    <span
        className={className}
        title={reading.fill_hint ?? undefined}
        role='img'
        aria-label={getAbsenceReason(reading)}
    >
        {getAbsenceLabel(reading)}
    </span>
);

interface UnitRowProps {
    reading: HardwareCounterUnitReading;
}

const UnitRow = ({ reading }: UnitRowProps) => {
    const name = HARDWARE_COUNTER_UNIT_LABELS[reading.unit] ?? reading.label;
    const { avg, min, max } = reading;

    if (reading.absence !== null || avg === null) {
        return (
            <>
                <span className='hardware-counter-unit-name'>{name}</span>
                <Absence
                    reading={reading}
                    className='hardware-counter-absent'
                />
            </>
        );
    }

    const average = formatStat(avg, reading);
    const hasRange = min !== null && max !== null;
    const range = hasRange ? `${formatStat(min, reading)}–${formatStat(max, reading)}` : '';

    return (
        <>
            <span className='hardware-counter-unit-name'>{name}</span>
            <div
                className='hardware-counter-bar'
                role='img'
                aria-label={hasRange ? `${name}: ${average} average, ${range} across cores` : `${name}: ${average}`}
                data-testid={`${TEST_IDS.HARDWARE_COUNTER_UNIT}-${reading.unit}`}
            >
                <div
                    className='hardware-counter-bar-fill'
                    style={{ width: `${clampPercent(avg)}%` }}
                />
                {hasRange && (
                    <div
                        className='hardware-counter-bar-range'
                        style={{ left: `${clampPercent(min)}%`, width: `${clampPercent(max) - clampPercent(min)}%` }}
                    />
                )}
            </div>
            <span className='hardware-counter-value'>
                {average}
                {hasRange && <span className='hardware-counter-range'> {range}</span>}
            </span>
        </>
    );
};

interface FamilyRowsProps {
    family: HardwareCounterFamilyReading;
}

const FamilyRows = ({ family }: FamilyRowsProps) => (
    <tbody>
        <tr className='hardware-counter-family-heading'>
            <th colSpan={STAT_COLUMNS.length + 1}>{HARDWARE_COUNTER_FAMILY_LABELS[family.family]}</th>
        </tr>
        {family.captured ? (
            family.metrics.map((metric) => (
                <tr key={metric.label}>
                    <td>{metric.label}</td>
                    {metric.absence !== null ? (
                        <td
                            colSpan={STAT_COLUMNS.length}
                            className='hardware-counter-missing-cell'
                        >
                            <MissingValue reason={getAbsenceReason(metric)} />
                        </td>
                    ) : (
                        STAT_COLUMNS.map(({ heading, read }) => (
                            <td key={heading}>{formatStat(read(metric), metric)}</td>
                        ))
                    )}
                </tr>
            ))
        ) : (
            <tr>
                <td
                    colSpan={STAT_COLUMNS.length + 1}
                    className='hardware-counter-absent'
                    title={family.fill_hint}
                    aria-label={getMissingReason(NOT_CAPTURED_LABEL, family.fill_hint)}
                >
                    {NOT_CAPTURED_LABEL}
                </td>
            </tr>
        )}
    </tbody>
);

interface AllCountersDialogProps {
    families: HardwareCounterFamilyReading[];
    deviceId: number | null;
    isOpen: boolean;
    onClose: () => void;
}

const AllCountersDialog = ({ families, deviceId, isOpen, onClose }: AllCountersDialogProps) => (
    <Dialog
        title={deviceId === null ? ALL_COUNTERS_TITLE : `${ALL_COUNTERS_TITLE}${getDeviceSuffix(deviceId)}`}
        icon={IconNames.DASHBOARD}
        isOpen={isOpen}
        onClose={onClose}
        className={classNames(Classes.DARK, 'hardware-counter-dialog')}
        backdropProps={DIALOG_BACKDROP_PROPS}
    >
        <DialogBody
            className='hardware-counter-dialog-body'
            useOverflowScrollContainer={false}
        >
            <p className='hardware-counter-caption'>{getAllCountersCaption(deviceId)}</p>
            <div
                className='hardware-counter-dialog-table'
                role='region'
                aria-label={ALL_COUNTERS_TITLE}
                // A scroll container must take focus to be keyboard-scrollable (WCAG 2.1.1).
                // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
                tabIndex={0}
            >
                <table className='hardware-counter-family-table'>
                    <thead>
                        <tr>
                            <th>Counter</th>
                            {STAT_COLUMNS.map(({ heading }) => (
                                <th key={heading}>{heading}</th>
                            ))}
                        </tr>
                    </thead>
                    {families.map((family) => (
                        <FamilyRows
                            key={family.family}
                            family={family}
                        />
                    ))}
                </table>
            </div>
        </DialogBody>
    </Dialog>
);

interface PerformanceModelProps {
    fpuUtil: number | null;
}

const PerformanceModel = ({ fpuUtil }: PerformanceModelProps) => (
    <div
        className='hardware-counter-model'
        data-testid={TEST_IDS.HARDWARE_COUNTER_MODEL}
    >
        <div className='hardware-counter-heading'>{MODEL_TITLE}</div>
        <div>
            FPU{' '}
            {fpuUtil !== null ? (
                <strong>{formatPercentage(fpuUtil, MODEL_DECIMALS)}</strong>
            ) : (
                <span className='hardware-counter-absent'>{NOT_MODELLED}</span>
            )}
        </div>
        <p className='hardware-counter-caption'>{MODEL_CAPTION}</p>
    </div>
);

interface OperationCountersProps {
    counters: OperationHardwareCounters;
    deviceId: number | null;
    deviceScope: HardwareCounterDeviceScope;
}

const OperationCounters = ({ counters, deviceId, deviceScope }: OperationCountersProps) => {
    if (!counters.op_has_counters) {
        return (
            <p
                className='hardware-counter-note'
                data-testid={TEST_IDS.HARDWARE_COUNTER_NOTE}
            >
                {counters.has_compute_kernel === false ? NO_COMPUTE_KERNEL : NOT_RECORDED}
            </p>
        );
    }

    return (
        <>
            <p className='hardware-counter-caption'>{getPanelCaption(deviceId, deviceScope)}</p>
            <div className='hardware-counter-units'>
                {counters.units.map((reading) => (
                    <UnitRow
                        key={reading.unit}
                        reading={reading}
                    />
                ))}
            </div>
            {counters.full_grid.length > 0 && (
                <p className='hardware-counter-grid'>
                    {FULL_GRID_LABEL}:{' '}
                    {counters.full_grid.map((grid, index) => (
                        <Fragment key={grid.unit}>
                            {index > 0 && ' · '}
                            {HARDWARE_COUNTER_UNIT_LABELS[grid.unit]}{' '}
                            {grid.value !== null ? (
                                formatHardwareCounterValue(grid.value, HardwareCounterMeasure.PERCENT)
                            ) : (
                                <MissingValue reason={NO_VALUE_REASON} />
                            )}
                        </Fragment>
                    ))}
                </p>
            )}
        </>
    );
};

interface UtilizationTabProps {
    counters: OperationHardwareCounters;
    deviceId: number | null;
    deviceScope: HardwareCounterDeviceScope;
}

const UtilizationTab = ({ counters, deviceId, deviceScope }: UtilizationTabProps) => {
    const [isAllCountersOpen, setIsAllCountersOpen] = useState(false);

    return (
        <>
            {counters.has_counters ? (
                <OperationCounters
                    counters={counters}
                    deviceId={deviceId}
                    deviceScope={deviceScope}
                />
            ) : (
                <div
                    className='hardware-counter-empty'
                    data-testid={TEST_IDS.HARDWARE_COUNTER_EMPTY}
                >
                    <p>{NO_REPORT_COUNTERS}</p>
                    <p>
                        {getHardwareCounterCaptureAdvice((fragment) => (
                            <code key={fragment}>{fragment}</code>
                        ))}
                    </p>
                </div>
            )}

            <PerformanceModel fpuUtil={counters.performance_model.fpu_util} />

            {counters.families.length > 0 && (
                <>
                    <Button
                        variant={ButtonVariant.MINIMAL}
                        size={Size.SMALL}
                        endIcon={IconNames.MAXIMIZE}
                        aria-haspopup='dialog'
                        onClick={() => setIsAllCountersOpen(true)}
                    >
                        {ALL_COUNTERS_LABEL}
                    </Button>
                    <AllCountersDialog
                        families={counters.families}
                        deviceId={deviceId}
                        isOpen={isAllCountersOpen}
                        onClose={() => setIsAllCountersOpen(false)}
                    />
                </>
            )}
        </>
    );
};

interface HardwareCounterPanelProps {
    counters: OperationHardwareCounters;
    // On a report of several devices a row is one device's, which the panel names.
    deviceScope?: HardwareCounterDeviceScope;
}

export const HardwareCounterPanel = ({
    counters,
    deviceScope = HardwareCounterDeviceScope.SINGLE_DEVICE,
}: HardwareCounterPanelProps) => {
    const [selectedTab, setSelectedTab] = useState(HardwareCounterTab.UTILIZATION);
    const deviceId = deviceScope === HardwareCounterDeviceScope.SINGLE_DEVICE ? null : counters.device_id;

    return (
        <div
            className='hardware-counter-panel'
            data-testid={TEST_IDS.HARDWARE_COUNTER_PANEL}
        >
            <div className='hardware-counter-heading'>
                {PANEL_TITLE}
                {deviceId !== null && (
                    <span
                        className='hardware-counter-device'
                        data-testid={TEST_IDS.HARDWARE_COUNTER_DEVICE}
                    >
                        {getDeviceSuffix(deviceId)}
                    </span>
                )}
            </div>
            <Tabs
                id={TABS_ID}
                selectedTabId={selectedTab}
                onChange={(tab: HardwareCounterTab) => setSelectedTab(tab)}
                renderActiveTabPanelOnly
            >
                <Tab
                    id={HardwareCounterTab.UTILIZATION}
                    title={UTILIZATION_TAB_TITLE}
                    panel={
                        <UtilizationTab
                            counters={counters}
                            deviceId={deviceId}
                            deviceScope={deviceScope}
                        />
                    }
                />
                <Tab
                    id={HardwareCounterTab.STALLS}
                    title={STALLS_TAB_TITLE}
                    panel={<DeviceOperationStalls stalls={counters.stalls} />}
                />
            </Tabs>
        </div>
    );
};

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
export const HardwareCounterPopover = ({
    perfId,
    deviceScope,
    onOpenChange,
    children,
}: HardwareCounterPopoverProps) => {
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

interface DeviceOperationUtilizationProps {
    perfId: number | null;
    isMultiDevice?: boolean;
}

/** Opens the operation's hardware counter panel, fetched on first open. */
const DeviceOperationUtilization = ({ perfId, isMultiDevice = false }: DeviceOperationUtilizationProps) => {
    if (perfId === null) {
        return null;
    }

    return (
        <HardwareCounterPopover
            perfId={perfId}
            // Operation details reads the linked report, whose rows always merge devices.
            deviceScope={
                isMultiDevice ? HardwareCounterDeviceScope.MERGED_DEVICES : HardwareCounterDeviceScope.SINGLE_DEVICE
            }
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

export default DeviceOperationUtilization;
