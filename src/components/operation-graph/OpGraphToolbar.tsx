// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Button, ButtonGroup, ButtonVariant, PopoverPosition, Switch, Tooltip } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { type FormEvent, type Ref, memo, useMemo, useRef } from 'react';
import classNames from 'classnames';
import GraphOpFilter, { type GraphOpFilterHandle } from '../GraphOpFilter';
import type { GraphFilterMode } from '../../definitions/GraphFilterMode';
import { HOT_OPS_TITLE } from '../../definitions/HotOps';
import { OpGraphBlockAction } from '../../definitions/OpGraphBlockAction';
import {
    CRITICAL_PATH_TOOLTIP,
    HOT_OPS_TOOLTIP,
    PERF_OVERLAY_TOOLTIP,
    PerfOverlayStatus,
} from '../../definitions/PerfOverlayStatus';
import { OpGraphGrouping } from './opGraphTypes';
import { type OpGraphToolbarPartners, useOpGraphToolbarFocus } from './useOpGraphToolbarFocus';
import 'styles/components/OpGraphToolbar.scss';

/** Paired with each `swatchClass` below, so the colours are keyed off our own class. */
const GROUPING_ACTIVE_CLASS = 'op-graph-grouping-active';

/**
 * The noun every per-mode string is built from: the accessible names on Expand and
 * Collapse, and the note that says which detector came up empty. The row was called
 * "Repeats" before layers existed, and a screen reader was still being told "unroll
 * all repeats" while the buttons acted on layers. #1976
 */
const GROUPING_NOUN: Readonly<Record<OpGraphGrouping, string>> = {
    [OpGraphGrouping.REPEATS]: 'repeats',
    [OpGraphGrouping.LAYERS]: 'layers',
};

/**
 * Descriptions rather than bare labels: "Layers" means nothing until a reader knows
 * it is reading op names, and the distinction from "Repeats" is the whole point of
 * offering both. #1976
 */
const GROUPING_OPTIONS = [
    {
        value: OpGraphGrouping.REPEATS,
        label: 'Repeats',
        description: 'Collapse subgraphs that repeat, whatever they do',
        // Tied to the colour its blocks are drawn in, so the control and the thing it
        // produces are recognisably the same feature. #1982
        swatchClass: 'op-graph-grouping-repeat',
    },
    {
        value: OpGraphGrouping.LAYERS,
        label: 'Layers',
        description: 'Collapse spans whose operation names identify them — attention, feed-forward, embedding',
        swatchClass: 'op-graph-grouping-layer',
    },
] as const;

interface PerfGatedSwitchProps {
    tooltipByStatus: Record<PerfOverlayStatus, string>;
    label: string;
    checked: boolean;
    onChange: (next: boolean) => void;
    perfOverlayStatus: PerfOverlayStatus;
    isDisabled: boolean;
}

// The perf switches all read per-op durations, so a report that can't feed the
// bars can't weigh the path or rank the list either — the gate below is that shared
// contract, held in one place so they can't drift apart. #1613
//
// The tooltip is bound to the Switch, not a wrapper: Blueprint targets the
// enclosing label, which still emits pointer events while the input is disabled —
// and disabled is when the tooltip explaining why matters most. #1880
const PerfGatedSwitch = ({
    tooltipByStatus,
    label,
    checked,
    onChange,
    perfOverlayStatus,
    isDisabled,
}: PerfGatedSwitchProps) => (
    <Tooltip
        placement={PopoverPosition.BOTTOM}
        content={tooltipByStatus[perfOverlayStatus]}
    >
        <Switch
            className='op-graph-toolbar-switch'
            checked={checked}
            onChange={(event: FormEvent<HTMLInputElement>) => onChange(event.currentTarget.checked)}
            label={label}
            disabled={isDisabled || perfOverlayStatus !== PerfOverlayStatus.READY}
        />
    </Tooltip>
);

interface OpGraphToolbarProps {
    filterRef: Ref<GraphOpFilterHandle>;
    query: string;
    onQueryChange: (next: string) => void;
    mode: GraphFilterMode;
    onModeChange: (next: GraphFilterMode) => void;
    isRegexInvalid: boolean;
    matchCount: number;
    currentMatchIndex: number | null;
    onPrevMatch: () => void;
    onNextMatch: () => void;
    selectedOperationId: number | null;
    previousOperationId: number | null;
    nextOperationId: number | null;
    onGoToOperation: (operationId: number) => void;
    onCenterOperation: (operationId: number) => void;
    hideDeallocate: boolean;
    onHideDeallocateChange: (next: boolean) => void;
    isDimUnrelatedEdges: boolean;
    onDimUnrelatedEdgesChange: (next: boolean) => void;
    isPerfOverlayActive: boolean;
    onPerfOverlayChange: (next: boolean) => void;
    isCriticalPathActive: boolean;
    onCriticalPathChange: (next: boolean) => void;
    isHotOpsActive: boolean;
    onHotOpsChange: (next: boolean) => void;
    perfOverlayStatus: PerfOverlayStatus;
    linkedOpCount: number;
    totalOpCount: number;
    isDisabled: boolean;
    hiddenMatchCount?: number;
    // Required, though the sole caller supplies them anyway: optional handlers let
    // `disabled={isDisabled || areAllBlocksExpanded}` render an enabled button whose
    // onClick is undefined — a silent no-op the type system should be catching.
    hasBlocks: boolean;
    grouping: OpGraphGrouping;
    onGroupingChange: (next: OpGraphGrouping) => void;
    /** How many blocks the active detector found, shown on its own button. */
    groupingBlockCount: number;
    collapseWeightLoads: boolean;
    onCollapseWeightLoadsChange: (next: boolean) => void;
    areAllBlocksExpanded: boolean;
    areAllBlocksCollapsed: boolean;
    onExpandAllBlocks: () => void;
    onCollapseAllBlocks: () => void;
}

const OpGraphToolbar = ({
    filterRef,
    query,
    onQueryChange,
    mode,
    onModeChange,
    isRegexInvalid,
    matchCount,
    currentMatchIndex,
    onPrevMatch,
    onNextMatch,
    selectedOperationId,
    previousOperationId,
    nextOperationId,
    onGoToOperation,
    onCenterOperation,
    hideDeallocate,
    onHideDeallocateChange,
    isDimUnrelatedEdges,
    onDimUnrelatedEdgesChange,
    isPerfOverlayActive,
    onPerfOverlayChange,
    isCriticalPathActive,
    onCriticalPathChange,
    isHotOpsActive,
    onHotOpsChange,
    perfOverlayStatus,
    linkedOpCount,
    totalOpCount,
    isDisabled,
    hiddenMatchCount = 0,
    hasBlocks,
    grouping,
    onGroupingChange,
    groupingBlockCount,
    collapseWeightLoads,
    onCollapseWeightLoadsChange,
    areAllBlocksExpanded,
    areAllBlocksCollapsed,
    onExpandAllBlocks,
    onCollapseAllBlocks,
}: OpGraphToolbarProps) => {
    const toolbarRef = useRef<HTMLDivElement>(null);
    const expandRef = useRef<HTMLButtonElement>(null);
    const collapseRef = useRef<HTMLButtonElement>(null);
    const partners = useMemo<readonly OpGraphToolbarPartners[]>(() => [[expandRef, collapseRef]], []);
    useOpGraphToolbarFocus(toolbarRef, partners, isDisabled);

    return (
        <div
            className='op-graph-toolbar'
            ref={toolbarRef}
        >
            <GraphOpFilter
                ref={filterRef}
                query={query}
                onQueryChange={onQueryChange}
                mode={mode}
                onModeChange={onModeChange}
                isRegexInvalid={isRegexInvalid}
                matchCount={matchCount}
                currentMatchIndex={currentMatchIndex}
                onPrev={onPrevMatch}
                onNext={onNextMatch}
                hiddenMatchCount={hiddenMatchCount}
                isDisabled={isDisabled}
                placeholderLabel='ID or name'
            />

            <div className='op-graph-toolbar-row'>
                <Tooltip
                    placement={PopoverPosition.BOTTOM}
                    content={`Go to previous operation ${previousOperationId}`}
                    disabled={isDisabled || previousOperationId === null}
                >
                    <Button
                        icon={IconNames.ARROW_LEFT}
                        variant={ButtonVariant.OUTLINED}
                        disabled={isDisabled || previousOperationId === null}
                        onClick={() => previousOperationId !== null && onGoToOperation(previousOperationId)}
                        aria-label={
                            previousOperationId !== null
                                ? `Go to previous operation ${previousOperationId}`
                                : 'No previous operation'
                        }
                    />
                </Tooltip>
                <Tooltip
                    placement={PopoverPosition.BOTTOM}
                    content={`Center on operation ${selectedOperationId}`}
                    disabled={isDisabled || selectedOperationId === null}
                >
                    <Button
                        variant={ButtonVariant.OUTLINED}
                        disabled={isDisabled || selectedOperationId === null}
                        onClick={() => selectedOperationId !== null && onCenterOperation(selectedOperationId)}
                        aria-label={
                            selectedOperationId !== null
                                ? `Center on operation ${selectedOperationId}`
                                : 'No operation selected'
                        }
                    >
                        {selectedOperationId}
                    </Button>
                </Tooltip>
                <Tooltip
                    placement={PopoverPosition.BOTTOM}
                    content={`Go to next operation ${nextOperationId}`}
                    disabled={isDisabled || nextOperationId === null}
                >
                    <Button
                        icon={IconNames.ARROW_RIGHT}
                        variant={ButtonVariant.OUTLINED}
                        disabled={isDisabled || nextOperationId === null}
                        onClick={() => nextOperationId !== null && onGoToOperation(nextOperationId)}
                        aria-label={
                            nextOperationId !== null ? `Go to next operation ${nextOperationId}` : 'No next operation'
                        }
                    />
                </Tooltip>

                <Switch
                    className='op-graph-toolbar-switch'
                    checked={hideDeallocate}
                    onChange={(event: FormEvent<HTMLInputElement>) =>
                        onHideDeallocateChange(event.currentTarget.checked)
                    }
                    label='Hide deallocate ops'
                    disabled={isDisabled}
                />

                <Tooltip
                    placement={PopoverPosition.BOTTOM}
                    // One clause, like the switches either side of it. The folded-block
                    // caveat that used to follow it is on screen already: a folded block
                    // reads `17 ops (6 weight)`, which says the same thing where the
                    // reader is looking when the question comes up. #2028
                    content='Draw each fan of weight loads feeding one node as a single node.'
                >
                    <Switch
                        className='op-graph-toolbar-switch op-graph-switch-weights'
                        checked={collapseWeightLoads}
                        onChange={(event: FormEvent<HTMLInputElement>) =>
                            onCollapseWeightLoadsChange(event.currentTarget.checked)
                        }
                        label='Collapse weight loads'
                        disabled={isDisabled}
                    />
                </Tooltip>

                <Switch
                    className='op-graph-toolbar-switch'
                    checked={isDimUnrelatedEdges}
                    onChange={(event: FormEvent<HTMLInputElement>) =>
                        onDimUnrelatedEdgesChange(event.currentTarget.checked)
                    }
                    label='Dim unrelated edges'
                    disabled={isDisabled}
                />
            </div>

            <div className='op-graph-toolbar-row'>
                <span className='op-graph-toolbar-group-label'>Grouping</span>
                {/* Rendered whatever the current mode found: gating this on `hasBlocks`
                    would strand a report whose repeats are empty, with no way to ask
                    for layers instead. #1976 */}
                <ButtonGroup>
                    {GROUPING_OPTIONS.map(({ value, label, description, swatchClass }) => (
                        <Tooltip
                            key={value}
                            content={description}
                            position={PopoverPosition.BOTTOM}
                        >
                            <Button
                                // App-owned active class beside Blueprint's own: the
                                // stylesheet colours the button from this one rather than
                                // from `.bp6-active`, so the palette does not depend on a
                                // Blueprint class name. #1982
                                className={classNames(swatchClass, {
                                    [GROUPING_ACTIVE_CLASS]: grouping === value,
                                })}
                                variant={ButtonVariant.OUTLINED}
                                active={grouping === value}
                                disabled={isDisabled}
                                onClick={() => onGroupingChange(value)}
                                aria-label={`Group by ${label.toLowerCase()}`}
                                aria-pressed={grouping === value}
                            >
                                {/* The count sits on the active button so the two
                                    strategies are comparable by switching, rather than
                                    by folding each and counting nodes. 89 repeats
                                    against 13 layers is the whole distinction. #1976 */}
                                {grouping === value && groupingBlockCount > 0
                                    ? `${label} (${groupingBlockCount})`
                                    : label}
                            </Button>
                        </Tooltip>
                    ))}
                </ButtonGroup>
                {hasBlocks ? (
                    <>
                        <Button
                            ref={expandRef}
                            variant={ButtonVariant.OUTLINED}
                            disabled={isDisabled || areAllBlocksExpanded}
                            onClick={onExpandAllBlocks}
                            aria-label={`${OpGraphBlockAction.EXPAND} all ${GROUPING_NOUN[grouping]}`}
                        >
                            {OpGraphBlockAction.EXPAND}
                        </Button>
                        <Button
                            ref={collapseRef}
                            variant={ButtonVariant.OUTLINED}
                            disabled={isDisabled || areAllBlocksCollapsed}
                            onClick={onCollapseAllBlocks}
                            aria-label={`${OpGraphBlockAction.COLLAPSE} all ${GROUPING_NOUN[grouping]}`}
                        >
                            {OpGraphBlockAction.COLLAPSE}
                        </Button>
                    </>
                ) : (
                    // Says which detector came up empty, so "nothing here" reads as an
                    // answer about this report rather than a broken control.
                    <span className='op-graph-toolbar-empty-note'>{`no ${GROUPING_NOUN[grouping]} detected`}</span>
                )}
            </div>

            <div className='op-graph-toolbar-row'>
                <span className='op-graph-toolbar-group-label'>Performance</span>
                <PerfGatedSwitch
                    tooltipByStatus={PERF_OVERLAY_TOOLTIP}
                    label={
                        perfOverlayStatus === PerfOverlayStatus.READY
                            ? `Perf overlay (${linkedOpCount}/${totalOpCount})`
                            : 'Perf overlay'
                    }
                    checked={isPerfOverlayActive}
                    onChange={onPerfOverlayChange}
                    perfOverlayStatus={perfOverlayStatus}
                    isDisabled={isDisabled}
                />

                <PerfGatedSwitch
                    tooltipByStatus={CRITICAL_PATH_TOOLTIP}
                    label='Highlight critical path'
                    checked={isCriticalPathActive}
                    onChange={onCriticalPathChange}
                    perfOverlayStatus={perfOverlayStatus}
                    isDisabled={isDisabled}
                />

                <PerfGatedSwitch
                    tooltipByStatus={HOT_OPS_TOOLTIP}
                    label={HOT_OPS_TITLE}
                    checked={isHotOpsActive}
                    onChange={onHotOpsChange}
                    perfOverlayStatus={perfOverlayStatus}
                    isDisabled={isDisabled}
                />
            </div>
        </div>
    );
};

export default memo(OpGraphToolbar);
