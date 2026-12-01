// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef } from 'react';
import { Checkbox, SegmentedControl, Size } from '@blueprintjs/core';
import classNames from 'classnames';
import { useAtom } from 'jotai';
import {
    DEFAULT_HOT_OPS_SETTINGS,
    HOT_OPS_LIMITS,
    HOT_OPS_NO_RANK_LABEL,
    HOT_OPS_TITLE,
    HotOpsSort,
} from '../../definitions/HotOps';
import { NO_PERF_DATA_LABEL } from '../../definitions/PerfOverlayStatus';
import { formatDuration, formatShareOfTotal } from '../../functions/formatting';
import { isHotOpsSort } from '../../functions/hotOpsSettings';
import { hotOpsSettingsAtom } from '../../store/app';
import { type HotOpRow, getVisibleHotOpRows } from './opGraphHotOps';
import { getPerfColorForNs } from './opGraphPerfOverlay';

const ALL_LIMIT = 'all';

const LIMIT_OPTIONS = [
    ...HOT_OPS_LIMITS.map((limit) => ({ label: `Top ${limit}`, value: String(limit) })),
    { label: 'All', value: ALL_LIMIT },
];

const SORT_OPTIONS = [
    { label: 'Slowest first', value: HotOpsSort.DURATION },
    { label: 'By ID', value: HotOpsSort.OPERATION_ID },
];

const limitFromOption = (value: string) =>
    value === ALL_LIMIT
        ? null
        : (HOT_OPS_LIMITS.find((limit) => String(limit) === value) ?? DEFAULT_HOT_OPS_SETTINGS.limit);

// Also how focus finds the rows after a build, so a rename in the styles alone breaks that. #2142
const ROW_CLASS = 'op-graph-hot-ops-row';

const getRowsIn = (list: HTMLElement) => Array.from(list.querySelectorAll<HTMLElement>(`.${ROW_CLASS}`));

/** What had focus in the list as it went inert, and its place among the rows when it is one. */
interface HeldFocus {
    element: HTMLElement;
    rowIndex: number | null;
}

const getFocusToHold = (section: HTMLElement, list: HTMLElement): HeldFocus | null => {
    const focused = document.activeElement;
    if (!(focused instanceof HTMLElement) || !section.contains(focused)) {
        return null;
    }
    return {
        element: focused,
        rowIndex: focused.classList.contains(ROW_CLASS) ? getRowsIn(list).indexOf(focused) : null,
    };
};

const getFocusTarget = ({ element, rowIndex }: HeldFocus, section: HTMLElement, list: HTMLElement): HTMLElement => {
    if (section.contains(element)) {
        return element;
    }
    const rows = getRowsIn(list);
    if (rowIndex === null || rows.length === 0) {
        return list;
    }
    return rows[Math.min(rowIndex, rows.length - 1)];
};

const isFocusOnPage = () => document.activeElement === null || document.activeElement === document.body;

interface OpGraphHotOpsPanelProps {
    rows: readonly HotOpRow[];
    linkedOpCount: number;
    totalNs: number;
    /** The legend's range, so a swatch matches the bar on its node. */
    minNs: number;
    maxNs: number;
    selectedOperationId: number | null;
    onSelectOperation: (operationId: number) => void;
    /** Shuts the list to input and focus without unmounting it, so it keeps its scroll. */
    isInert: boolean;
}

const OpGraphHotOpsPanel = ({
    rows,
    linkedOpCount,
    totalNs,
    minNs,
    maxNs,
    selectedOperationId,
    onSelectOperation,
    isInert,
}: OpGraphHotOpsPanelProps) => {
    const titleId = useId();
    const sectionRef = useRef<HTMLElement>(null);
    const listRef = useRef<HTMLOListElement>(null);
    const clickedOperationIdRef = useRef<number | null>(null);
    const heldFocusRef = useRef<HeldFocus | null>(null);
    const [settings, setSettings] = useAtom(hotOpsSettingsAtom);
    const { limit, sort, hideUnlinked, markOnGraph } = settings;
    const visibleRows = useMemo(() => getVisibleHotOpRows(rows, settings), [rows, settings]);
    const hasUnlinked = useMemo(() => rows.some((row) => row.rank === null), [rows]);

    const handleRowSelect = useCallback(
        (operationId: number) => {
            clickedOperationIdRef.current = operationId;
            onSelectOperation(operationId);
        },
        [onSelectOperation],
    );

    // The details that open below the list shorten it and can hide the row just clicked. Scrolled by
    // hand, because `scrollIntoView` can also scroll ancestors, `overflow: hidden` ones included. #2087
    useLayoutEffect(() => {
        const clickedId = clickedOperationIdRef.current;
        clickedOperationIdRef.current = null;
        if (clickedId === null || clickedId !== selectedOperationId) {
            return;
        }
        const list = listRef.current;
        const row = list?.querySelector('[aria-current="true"]');
        if (!list || !row) {
            return;
        }
        const overflow = row.getBoundingClientRect().bottom - list.getBoundingClientRect().bottom;
        if (overflow > 0) {
            list.scrollTop += overflow;
        }
    }, [selectedOperationId]);

    // Going inert takes focus off the list, so it goes back once the build lands unless the reader moved on. #2142
    useLayoutEffect(() => {
        const section = sectionRef.current;
        const list = listRef.current;
        if (!section || !list) {
            return;
        }
        if (isInert) {
            heldFocusRef.current = getFocusToHold(section, list);
        }
        // React 18 has no `inert` prop; on React 19 this becomes `inert={isInert}`.
        section.toggleAttribute('inert', isInert);
        const held = heldFocusRef.current;
        if (!isInert && held !== null) {
            heldFocusRef.current = null;
            if (isFocusOnPage()) {
                getFocusTarget(held, section, list).focus({ preventScroll: true });
            }
        }
    }, [isInert]);

    // A click or a focus move during the build means the reader moved on, even if focus is on the page when it lands.
    useEffect(() => {
        if (!isInert) {
            return undefined;
        }
        const forgetHeldFocus = () => {
            heldFocusRef.current = null;
        };
        document.addEventListener('pointerdown', forgetHeldFocus, true);
        document.addEventListener('focusin', forgetHeldFocus, true);
        return () => {
            document.removeEventListener('pointerdown', forgetHeldFocus, true);
            document.removeEventListener('focusin', forgetHeldFocus, true);
        };
    }, [isInert]);

    return (
        <section
            ref={sectionRef}
            className='op-graph-hot-ops'
            aria-labelledby={titleId}
        >
            <header className='op-graph-hot-ops-header'>
                <h2
                    id={titleId}
                    className='op-graph-hot-ops-title'
                >
                    {HOT_OPS_TITLE}
                </h2>
                <span className='op-graph-panel-section-count'>{linkedOpCount}</span>
            </header>
            <div className='op-graph-hot-ops-controls'>
                <SegmentedControl
                    aria-label='Rows to show'
                    size={Size.SMALL}
                    options={LIMIT_OPTIONS}
                    value={limit === null ? ALL_LIMIT : String(limit)}
                    onValueChange={(value) => setSettings((current) => ({ ...current, limit: limitFromOption(value) }))}
                />
                <SegmentedControl
                    aria-label='Sort order'
                    size={Size.SMALL}
                    options={SORT_OPTIONS}
                    value={sort}
                    onValueChange={(value) =>
                        setSettings((current) => (isHotOpsSort(value) ? { ...current, sort: value } : current))
                    }
                />
                <Checkbox
                    className='op-graph-hot-ops-checkbox'
                    label='Mark on graph'
                    checked={markOnGraph}
                    onChange={() => setSettings((current) => ({ ...current, markOnGraph: !current.markOnGraph }))}
                />
                {hasUnlinked ? (
                    <Checkbox
                        className='op-graph-hot-ops-checkbox'
                        label='Hide ops without perf data'
                        checked={hideUnlinked}
                        onChange={() => setSettings((current) => ({ ...current, hideUnlinked: !current.hideUnlinked }))}
                    />
                ) : null}
            </div>
            <ol
                ref={listRef}
                className='op-graph-hot-ops-list'
                aria-labelledby={titleId}
                tabIndex={-1}
            >
                {visibleRows.map((row) => (
                    <li key={row.operationId}>
                        <HotOpRowButton
                            row={row}
                            totalNs={totalNs}
                            color={
                                row.deviceTimeNs === null
                                    ? undefined
                                    : getPerfColorForNs(row.deviceTimeNs, minNs, maxNs)
                            }
                            isSelected={row.operationId === selectedOperationId}
                            onSelect={handleRowSelect}
                        />
                    </li>
                ))}
            </ol>
        </section>
    );
};

interface HotOpRowButtonProps {
    row: HotOpRow;
    totalNs: number;
    color: string | undefined;
    isSelected: boolean;
    onSelect: (operationId: number) => void;
}

const HotOpRowButton = memo(({ row, totalNs, color, isSelected, onSelect }: HotOpRowButtonProps) => {
    const { operationId, name, deviceTimeNs, rank } = row;

    return (
        <button
            type='button'
            className={classNames(ROW_CLASS, { 'is-selected': isSelected })}
            aria-current={isSelected ? 'true' : undefined}
            title={`${operationId} ${name}`}
            onClick={() => onSelect(operationId)}
        >
            <span className='op-graph-hot-ops-rank'>{rank ?? HOT_OPS_NO_RANK_LABEL}</span>
            <span
                className='op-graph-hot-ops-swatch'
                style={color === undefined ? undefined : { backgroundColor: color }}
                aria-hidden='true'
            />
            <span className='op-graph-hot-ops-id'>{operationId}</span>
            <span className='op-graph-hot-ops-name'>{name}</span>
            <span className='op-graph-hot-ops-duration'>
                {deviceTimeNs === null ? NO_PERF_DATA_LABEL : formatDuration(deviceTimeNs)}
            </span>
            <span className='op-graph-hot-ops-share'>
                {deviceTimeNs === null ? '' : formatShareOfTotal(deviceTimeNs, totalNs)}
            </span>
        </button>
    );
});

HotOpRowButton.displayName = 'HotOpRowButton';

export default memo(OpGraphHotOpsPanel);
