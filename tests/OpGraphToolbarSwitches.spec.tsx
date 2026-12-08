// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

import OpGraphToolbar from '../src/components/operation-graph/OpGraphToolbar';
import { OpGraphGrouping } from '../src/components/operation-graph/opGraphTypes';
import {
    CRITICAL_PATH_TOOLTIP,
    HOT_OPS_TOOLTIP,
    PERF_OVERLAY_TOOLTIP,
    PerfOverlayStatus,
} from '../src/definitions/PerfOverlayStatus';
import { GraphFilterMode } from '../src/definitions/GraphFilterMode';
import { OpGraphBlockAction } from '../src/definitions/OpGraphBlockAction';
import { dropFocusAsDisabled, dropFocusFromUnfocusable, ignoreFocusOnUnfocusable } from './helpers/focusFixup';
import { blockButton, hideDeallocateSwitch, pressEnterOnBlueprintButton } from './helpers/opGraphFixtures';

interface RenderToolbarOptions {
    grouping?: OpGraphGrouping;
    onGroupingChange?: (next: OpGraphGrouping) => void;
    groupingBlockCount?: number;
    collapseWeightLoads?: boolean;
    onCollapseWeightLoadsChange?: (next: boolean) => void;
    status: PerfOverlayStatus;
    onPerfOverlayChange?: (next: boolean) => void;
    onCriticalPathChange?: (next: boolean) => void;
    isHotOpsActive?: boolean;
    onHotOpsChange?: (next: boolean) => void;
    onDimUnrelatedEdgesChange?: (next: boolean) => void;
    isDisabled?: boolean;
    hasBlocks?: boolean;
    areAllBlocksExpanded?: boolean;
    areAllBlocksCollapsed?: boolean;
    onExpandAllBlocks?: () => void;
    onCollapseAllBlocks?: () => void;
    selectedOperationId?: number | null;
    previousOperationId?: number | null;
    nextOperationId?: number | null;
    onGoToOperation?: (operationId: number) => void;
    onCenterOperation?: (operationId: number) => void;
}

const toolbarElement = ({
    status,
    onPerfOverlayChange = vi.fn(),
    onCriticalPathChange = vi.fn(),
    isHotOpsActive = false,
    onHotOpsChange = vi.fn(),
    onDimUnrelatedEdgesChange = vi.fn(),
    isDisabled = false,
    hasBlocks = false,
    areAllBlocksExpanded = false,
    areAllBlocksCollapsed = true,
    onExpandAllBlocks = vi.fn(),
    onCollapseAllBlocks = vi.fn(),
    grouping = OpGraphGrouping.REPEATS,
    onGroupingChange = vi.fn(),
    groupingBlockCount = 0,
    collapseWeightLoads = true,
    onCollapseWeightLoadsChange = vi.fn(),
    selectedOperationId = 1,
    previousOperationId = null,
    nextOperationId = 2,
    onGoToOperation = vi.fn(),
    onCenterOperation = vi.fn(),
}: RenderToolbarOptions) => {
    return (
        <OpGraphToolbar
            filterRef={null}
            query=''
            onQueryChange={vi.fn()}
            mode={GraphFilterMode.SUBSTRING}
            onModeChange={vi.fn()}
            isRegexInvalid={false}
            matchCount={0}
            currentMatchIndex={null}
            grouping={grouping}
            onGroupingChange={onGroupingChange}
            groupingBlockCount={groupingBlockCount}
            collapseWeightLoads={collapseWeightLoads}
            onCollapseWeightLoadsChange={onCollapseWeightLoadsChange}
            onPrevMatch={vi.fn()}
            onNextMatch={vi.fn()}
            selectedOperationId={selectedOperationId}
            previousOperationId={previousOperationId}
            nextOperationId={nextOperationId}
            onGoToOperation={onGoToOperation}
            onCenterOperation={onCenterOperation}
            hideDeallocate
            onHideDeallocateChange={vi.fn()}
            isDimUnrelatedEdges={false}
            onDimUnrelatedEdgesChange={onDimUnrelatedEdgesChange}
            isPerfOverlayActive={false}
            onPerfOverlayChange={onPerfOverlayChange}
            isCriticalPathActive={false}
            onCriticalPathChange={onCriticalPathChange}
            isHotOpsActive={isHotOpsActive}
            onHotOpsChange={onHotOpsChange}
            perfOverlayStatus={status}
            linkedOpCount={180}
            totalOpCount={302}
            isDisabled={isDisabled}
            hasBlocks={hasBlocks}
            areAllBlocksExpanded={areAllBlocksExpanded}
            areAllBlocksCollapsed={areAllBlocksCollapsed}
            onExpandAllBlocks={onExpandAllBlocks}
            onCollapseAllBlocks={onCollapseAllBlocks}
        />
    );
};

const renderToolbar = (options: RenderToolbarOptions) => render(toolbarElement(options));

// Blueprint's own wrapper and the tooltip's hover target, so this queries the
// element a user reaches for rather than a test-only container.
const switchNamed = (label: RegExp) => {
    const host = screen.getByText(label).closest('label') as HTMLElement;
    return { label: host, input: host.querySelector('input') as HTMLInputElement };
};

const perfOverlaySwitch = () => switchNamed(/^Perf overlay/);
const criticalPathSwitch = () => switchNamed(/^Highlight critical path/);
const hotOpsSwitch = () => switchNamed(/^Slowest operations/);

afterEach(cleanup);

describe('perf overlay switch', () => {
    it('is operable and counts the linked ops once the reports line up', () => {
        renderToolbar({ status: PerfOverlayStatus.READY });

        expect(perfOverlaySwitch().input).toBeEnabled();
        // The share of the graph the overlay can speak for. Without it, a mostly
        // unmatched report looks identical to a fully matched one. #1610
        expect(screen.getByText('Perf overlay (180/302)')).toBeInTheDocument();
    });

    it('drops the count when there is nothing linked to count', () => {
        renderToolbar({ status: PerfOverlayStatus.UNLINKED });

        expect(screen.getByText('Perf overlay')).toBeInTheDocument();
        expect(screen.queryByText(/180\/302/)).not.toBeInTheDocument();
    });

    it.each([
        ['no report loaded', PerfOverlayStatus.UNAVAILABLE, false],
        ['a report that does not match', PerfOverlayStatus.UNLINKED, false],
        // The other half of the switch's disjunction: mid-build the op ids the
        // overlay keys on are about to be replaced, so a report that lines up
        // perfectly still must not be switchable yet.
        ['a graph still being laid out', PerfOverlayStatus.READY, true],
    ])('cannot be turned on with %s', (_label, status, isDisabled) => {
        renderToolbar({ status, isDisabled });

        expect(perfOverlaySwitch().input).toBeDisabled();
    });

    it('turns on when toggled', () => {
        const onPerfOverlayChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, onPerfOverlayChange });

        fireEvent.click(perfOverlaySwitch().input);

        expect(onPerfOverlayChange).toHaveBeenCalledWith(true);
    });
});

describe('critical path switch', () => {
    it('is operable once the reports line up', () => {
        renderToolbar({ status: PerfOverlayStatus.READY });

        expect(criticalPathSwitch().input).toBeEnabled();
    });

    it.each([
        ['no report loaded', PerfOverlayStatus.UNAVAILABLE, false],
        ['a report that does not match', PerfOverlayStatus.UNLINKED, false],
        ['a graph still being laid out', PerfOverlayStatus.READY, true],
    ])('cannot be turned on with %s', (_label, status, isDisabled) => {
        // Same gate as the overlay: both read per-op durations, so a report that
        // can't feed the bars can't weigh the path either. The path is computed
        // over the built graph, so a rebuild in flight bars it for the same reason.
        renderToolbar({ status, isDisabled });

        expect(criticalPathSwitch().input).toBeDisabled();
    });

    it('turns on when toggled', () => {
        const onCriticalPathChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, onCriticalPathChange });

        fireEvent.click(criticalPathSwitch().input);

        expect(onCriticalPathChange).toHaveBeenCalledWith(true);
    });

    it('is independent of the overlay switch', () => {
        // The path can be traced with the bars off, so the two switches must not
        // share a handler.
        const onPerfOverlayChange = vi.fn();
        const onCriticalPathChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, onPerfOverlayChange, onCriticalPathChange });

        fireEvent.click(criticalPathSwitch().input);

        expect(onCriticalPathChange).toHaveBeenCalledWith(true);
        expect(onPerfOverlayChange).not.toHaveBeenCalled();
    });
});

describe('slowest operations switch', () => {
    it('is operable once the reports line up', () => {
        renderToolbar({ status: PerfOverlayStatus.READY });

        expect(hotOpsSwitch().input).toBeEnabled();
        expect(hotOpsSwitch().input).not.toBeChecked();
    });

    it.each([
        ['no report loaded', PerfOverlayStatus.UNAVAILABLE, false],
        ['a report that does not match', PerfOverlayStatus.UNLINKED, false],
        ['a graph still being laid out', PerfOverlayStatus.READY, true],
    ])('cannot be turned on with %s', (_label, status, isDisabled) => {
        // The list ranks the overlay's durations, so it shares the overlay's gate.
        renderToolbar({ status, isDisabled });

        expect(hotOpsSwitch().input).toBeDisabled();
    });

    it('turns on when toggled, apart from the other perf switches', () => {
        const onHotOpsChange = vi.fn();
        const onPerfOverlayChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, onHotOpsChange, onPerfOverlayChange });

        fireEvent.click(hotOpsSwitch().input);

        expect(onHotOpsChange).toHaveBeenCalledWith(true);
        expect(onPerfOverlayChange).not.toHaveBeenCalled();
    });

    it('reads as on while the list is shown', () => {
        renderToolbar({ status: PerfOverlayStatus.READY, isHotOpsActive: true });

        expect(hotOpsSwitch().input).toBeChecked();
    });
});

describe('performance row', () => {
    it('holds the perf switches apart from the graph switches', () => {
        renderToolbar({ status: PerfOverlayStatus.READY });

        const row = screen.getByText('Performance').closest('.op-graph-toolbar-row') as HTMLElement;
        for (const perfSwitch of [perfOverlaySwitch(), criticalPathSwitch(), hotOpsSwitch()]) {
            expect(row).toContainElement(perfSwitch.input);
        }
        expect(row).not.toContainElement(switchNamed(/^Dim unrelated edges/).input);
    });
});

describe('operation navigation', () => {
    const renderAtOperation = (overrides: Partial<RenderToolbarOptions> = {}) => {
        const onGoToOperation = vi.fn();
        const onCenterOperation = vi.fn();
        renderToolbar({
            status: PerfOverlayStatus.READY,
            selectedOperationId: 2,
            previousOperationId: 1,
            nextOperationId: 3,
            onGoToOperation,
            onCenterOperation,
            ...overrides,
        });
        return { onGoToOperation, onCenterOperation };
    };

    it.each<[string, Partial<RenderToolbarOptions>, string]>([
        ['nothing is selected', { selectedOperationId: null }, 'No operation selected'],
        ['the graph is being laid out', { isDisabled: true }, 'Center on operation 2'],
    ])('disables Center while %s', (_, overrides, name) => {
        const { onGoToOperation, onCenterOperation } = renderAtOperation(overrides);
        const center = screen.getByRole('button', { name });

        fireEvent.click(center);

        expect(center).toBeDisabled();
        expect(onCenterOperation).not.toHaveBeenCalled();
        expect(onGoToOperation).not.toHaveBeenCalled();
    });

    it('centres on the selected operation rather than stepping to it', () => {
        const { onGoToOperation, onCenterOperation } = renderAtOperation();

        fireEvent.click(screen.getByRole('button', { name: 'Center on operation 2' }));

        expect(onCenterOperation).toHaveBeenCalledExactlyOnceWith(2);
        expect(onGoToOperation).not.toHaveBeenCalled();
    });

    it.each([
        ['Go to previous operation 1', 1],
        ['Go to next operation 3', 3],
    ])('steps with "%s" rather than centring', (name, operationId) => {
        const { onGoToOperation, onCenterOperation } = renderAtOperation();

        fireEvent.click(screen.getByRole('button', { name }));

        expect(onGoToOperation).toHaveBeenCalledExactlyOnceWith(operationId);
        expect(onCenterOperation).not.toHaveBeenCalled();
    });
});

describe('dim unrelated edges switch', () => {
    it('turns on when toggled', () => {
        const onDimUnrelatedEdgesChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, onDimUnrelatedEdgesChange });

        fireEvent.click(switchNamed(/^Dim unrelated edges/).input);

        expect(onDimUnrelatedEdgesChange).toHaveBeenCalledWith(true);
    });

    it('is disabled while the graph is being laid out', () => {
        renderToolbar({ status: PerfOverlayStatus.READY, isDisabled: true });

        expect(switchNamed(/^Dim unrelated edges/).input).toBeDisabled();
    });
});

describe('switch tooltips', () => {
    // Disabled is when the tooltip matters most, so "reachable while disabled"
    // is the property worth holding — not today's markup.
    it.each([
        ['unavailable', PerfOverlayStatus.UNAVAILABLE],
        ['unlinked', PerfOverlayStatus.UNLINKED],
        ['ready', PerfOverlayStatus.READY],
    ])('explains the %s overlay state on hover', async (_label, status) => {
        renderToolbar({ status });

        fireEvent.mouseEnter(perfOverlaySwitch().label);

        await waitFor(() => expect(screen.getByText(PERF_OVERLAY_TOOLTIP[status])).toBeInTheDocument());
    });

    it.each([
        ['unavailable', PerfOverlayStatus.UNAVAILABLE],
        ['unlinked', PerfOverlayStatus.UNLINKED],
        ['ready', PerfOverlayStatus.READY],
    ])('explains the %s critical path state on hover', async (_label, status) => {
        renderToolbar({ status });

        fireEvent.mouseEnter(criticalPathSwitch().label);

        await waitFor(() => expect(screen.getByText(CRITICAL_PATH_TOOLTIP[status])).toBeInTheDocument());
    });

    it.each([
        ['unavailable', PerfOverlayStatus.UNAVAILABLE],
        ['unlinked', PerfOverlayStatus.UNLINKED],
        ['ready', PerfOverlayStatus.READY],
    ])('explains the %s slowest-operations state on hover', async (_label, status) => {
        renderToolbar({ status });

        fireEvent.mouseEnter(hotOpsSwitch().label);

        await waitFor(() => expect(screen.getByText(HOT_OPS_TOOLTIP[status])).toBeInTheDocument());
    });
});

// Each Repeats button has two independent disable reasons; only the
// all-expanded / all-collapsed one was covered. Mid-build is the one that matters,
// where an unroll would be queued against a node set about to be replaced. #1944
describe('grouping control', () => {
    it('offers both detectors and marks the active one', () => {
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: true });

        expect(screen.getByRole('button', { name: 'Group by repeats' })).toHaveAttribute('aria-pressed', 'true');
        expect(screen.getByRole('button', { name: 'Group by layers' })).toHaveAttribute('aria-pressed', 'false');
    });

    it.each([
        ['repeats', 'Collapse subgraphs that repeat, whatever they do'],
        ['layers', 'Collapse spans whose operation names identify them — attention, feed-forward, embedding'],
    ])('describes what grouping by %s collapses on hover', async (noun, description) => {
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: true });

        fireEvent.mouseEnter(screen.getByRole('button', { name: `Group by ${noun}` }));

        await waitFor(() => expect(screen.getByText(description)).toBeInTheDocument());
    });

    it('gives each grouping control the class its blocks are coloured by', () => {
        // The control and the blocks it produces have to be recognisably one feature, so
        // the class the stylesheet colours is asserted here rather than left to a visual
        // check that nothing runs. #1982
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: true });

        expect(screen.getByRole('button', { name: 'Group by repeats' })).toHaveClass('op-graph-grouping-repeat');
        expect(screen.getByRole('button', { name: 'Group by layers' })).toHaveClass('op-graph-grouping-layer');
    });

    it("marks the active control with our own class, not only Blueprint's", () => {
        // The fill is keyed off this class so the palette does not depend on
        // `.bp6-active` surviving a Blueprint upgrade. #1982
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: true, grouping: OpGraphGrouping.LAYERS });

        expect(screen.getByRole('button', { name: 'Group by layers' })).toHaveClass('op-graph-grouping-active');
        expect(screen.getByRole('button', { name: 'Group by repeats' })).not.toHaveClass('op-graph-grouping-active');
    });

    it('reports the mode the user picked', () => {
        const onGroupingChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: true, onGroupingChange });

        fireEvent.click(screen.getByRole('button', { name: 'Group by layers' }));

        expect(onGroupingChange).toHaveBeenCalledWith(OpGraphGrouping.LAYERS);
    });

    it('stays available when the active detector found nothing', () => {
        // Gating this row on `hasBlocks` stranded any report without repeats: the
        // control that would ask for layers instead was the one being hidden. #1976
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: false });

        expect(screen.getByRole('button', { name: 'Group by layers' })).toBeEnabled();
        expect(screen.getByText('no repeats detected')).toBeInTheDocument();
    });

    it('names the detector that came up empty', () => {
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: false, grouping: OpGraphGrouping.LAYERS });

        expect(screen.getByText('no layers detected')).toBeInTheDocument();
        expect(screen.queryByText('no repeats detected')).toBeNull();
    });
});

describe('weight-load control', () => {
    it('carries the swatch class that ties it to the fan colour', () => {
        renderToolbar({ status: PerfOverlayStatus.READY });

        expect(screen.getByLabelText('Collapse weight loads').closest('label')).toHaveClass('op-graph-switch-weights');
    });

    it('reports the value the user switched to', () => {
        const onCollapseWeightLoadsChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, collapseWeightLoads: true, onCollapseWeightLoadsChange });

        fireEvent.click(screen.getByLabelText('Collapse weight loads'));

        expect(onCollapseWeightLoadsChange).toHaveBeenCalledWith(false);
    });

    it('switches back on from off', () => {
        const onCollapseWeightLoadsChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, collapseWeightLoads: false, onCollapseWeightLoadsChange });

        fireEvent.click(screen.getByLabelText('Collapse weight loads'));

        expect(onCollapseWeightLoadsChange).toHaveBeenCalledWith(true);
    });

    it('is not gated on the perf overlay, unlike the switches beside it', () => {
        // It sits in the same row as two perf-gated switches, so the thing worth pinning
        // is that it does not inherit their gate: fans exist whether or not a
        // performance report was loaded.
        const onCollapseWeightLoadsChange = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.UNAVAILABLE, onCollapseWeightLoadsChange });

        const control = screen.getByLabelText('Collapse weight loads');
        expect(control).toBeEnabled();

        fireEvent.click(control);

        expect(onCollapseWeightLoadsChange).toHaveBeenCalledTimes(1);
    });

    it('sits ahead of the perf-gated switches rather than between them', () => {
        // It landed between `Perf overlay` and `Highlight critical path` first, splitting
        // that pair, which is what made the row read as misaligned. The invariant is the
        // ordering, so that is what is asserted. #1980
        const { container } = renderToolbar({ status: PerfOverlayStatus.READY });
        const order = [...container.querySelectorAll('.op-graph-toolbar-switch')].map((node) => node.textContent ?? '');

        const indexOf = (label: string) => order.findIndex((text) => text.includes(label));

        expect(indexOf('Collapse weight loads')).toBeGreaterThan(-1);
        expect(indexOf('Collapse weight loads')).toBeLessThan(indexOf('Perf overlay'));
        expect(indexOf('Perf overlay')).toBeLessThan(indexOf('Highlight critical path'));
    });
});

describe('accessible names follow the grouping mode', () => {
    it.each([
        ['repeats', OpGraphGrouping.REPEATS],
        ['layers', OpGraphGrouping.LAYERS],
    ])('says %s, starting with the word on the button', (noun, grouping) => {
        // The row was called "Repeats" before layers existed, so a screen reader was
        // told "unroll all repeats" while the buttons acted on layers. #1976
        // Voice control users say the word they can see, so the name has to contain it.
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: true, grouping });

        expect(screen.getByRole('button', { name: `Expand all ${noun}` })).toHaveTextContent(/^Expand$/);
        expect(screen.getByRole('button', { name: `Collapse all ${noun}` })).toHaveTextContent(/^Collapse$/);
    });
});

describe('repeats controls', () => {
    const repeatsButtons = () => ({
        expand: screen.getByRole('button', { name: 'Expand all repeats' }),
        collapse: screen.getByRole('button', { name: 'Collapse all repeats' }),
    });

    it('stays out of the toolbar when the report has no repeats', () => {
        renderToolbar({ status: PerfOverlayStatus.READY, hasBlocks: false });

        expect(screen.queryByRole('button', { name: 'Expand all repeats' })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Collapse all repeats' })).not.toBeInTheDocument();
    });

    it('offers both directions when some blocks are unrolled and some are not', () => {
        renderToolbar({
            status: PerfOverlayStatus.READY,
            hasBlocks: true,
            areAllBlocksExpanded: false,
            areAllBlocksCollapsed: false,
        });

        const { expand, collapse } = repeatsButtons();
        expect(expand).toBeEnabled();
        expect(collapse).toBeEnabled();
    });

    it('disables both mid-build, whatever the fold state', () => {
        renderToolbar({
            status: PerfOverlayStatus.READY,
            isDisabled: true,
            hasBlocks: true,
            areAllBlocksExpanded: false,
            areAllBlocksCollapsed: false,
        });

        const { expand, collapse } = repeatsButtons();
        expect(expand).toBeDisabled();
        expect(collapse).toBeDisabled();
    });

    it('disables only the direction that would do nothing', () => {
        renderToolbar({
            status: PerfOverlayStatus.READY,
            hasBlocks: true,
            areAllBlocksExpanded: true,
            areAllBlocksCollapsed: false,
        });

        const { expand, collapse } = repeatsButtons();
        expect(expand).toBeDisabled();
        expect(collapse).toBeEnabled();
    });

    it('disables the other direction when everything is already folded', () => {
        // The two flags are independent props, not one tri-state, so the branch above
        // says nothing about this one — and this is the state a report opens in once
        // Collapse all has been applied.
        renderToolbar({
            status: PerfOverlayStatus.READY,
            hasBlocks: true,
            areAllBlocksExpanded: false,
            areAllBlocksCollapsed: true,
        });

        const { expand, collapse } = repeatsButtons();
        expect(collapse).toBeDisabled();
        expect(expand).toBeEnabled();
    });
});

describe('keyboard focus (#2466)', () => {
    beforeEach(ignoreFocusOnUnfocusable);

    const BLOCKS_FOLDED = { hasBlocks: true, areAllBlocksExpanded: false, areAllBlocksCollapsed: true };
    const BLOCKS_OPEN = { hasBlocks: true, areAllBlocksExpanded: true, areAllBlocksCollapsed: false };
    const BLOCKS_MIXED = { hasBlocks: true, areAllBlocksExpanded: false, areAllBlocksCollapsed: false };

    const groupByLayers = () => screen.getByRole('button', { name: 'Group by layers' });
    const filterInput = () => screen.getByPlaceholderText('Filter ops (substring)');

    // The parent's half of a build past the spinner delay, and Chromium dropping focus off the disabled control.
    const startSlowBuild = (
        rerender: (ui: ReturnType<typeof toolbarElement>) => void,
        options: RenderToolbarOptions,
    ) => {
        rerender(toolbarElement({ ...options, isDisabled: true }));
        dropFocusFromUnfocusable();
    };

    it.each([
        [OpGraphBlockAction.EXPAND, OpGraphBlockAction.COLLAPSE, BLOCKS_FOLDED, BLOCKS_OPEN],
        [OpGraphBlockAction.COLLAPSE, OpGraphBlockAction.EXPAND, BLOCKS_OPEN, BLOCKS_FOLDED],
    ])(
        'hands focus from %s all to %s all once there is nothing left for it to do',
        (pressedAction, partnerAction, before, after) => {
            const onExpandAllBlocks = vi.fn();
            const onCollapseAllBlocks = vi.fn();
            const options = { status: PerfOverlayStatus.READY, onExpandAllBlocks, onCollapseAllBlocks, ...before };
            const { rerender } = renderToolbar(options);
            const pressed = blockButton(pressedAction);

            pressEnterOnBlueprintButton(pressed);
            expect(onExpandAllBlocks.mock.calls.length + onCollapseAllBlocks.mock.calls.length).toBe(1);
            rerender(toolbarElement({ ...options, ...after }));

            expect(pressed).toBeDisabled();
            expect(blockButton(partnerAction)).toHaveFocus();
        },
    );

    it.each([
        ['Hide deallocate ops', hideDeallocateSwitch],
        ['Group by layers', groupByLayers],
        ['Collapse all', () => blockButton(OpGraphBlockAction.COLLAPSE)],
        ['the filter', filterInput],
        // Its tooltip is switched off mid-build, unlike those on the buttons above.
        ['Center', () => screen.getByRole('button', { name: 'Center on operation 1' })],
        ['Perf overlay', () => perfOverlaySwitch().input],
    ])('gives focus back to %s once the build that disabled it is over', (_name, control) => {
        const options = { status: PerfOverlayStatus.READY, ...BLOCKS_MIXED };
        const { rerender } = renderToolbar(options);
        control().focus();

        startSlowBuild(rerender, options);
        expect(control()).toBeDisabled();
        expect(document.body).toHaveFocus();

        rerender(toolbarElement(options));
        expect(control()).toHaveFocus();
    });

    it('keeps holding focus through a render mid-build', () => {
        const options = { status: PerfOverlayStatus.READY };
        const { rerender } = renderToolbar(options);
        hideDeallocateSwitch().focus();
        startSlowBuild(rerender, options);

        // As a filter keystroke or a perf data change does while the build runs.
        rerender(toolbarElement({ ...options, isDisabled: true, groupingBlockCount: 3 }));
        rerender(toolbarElement(options));

        expect(hideDeallocateSwitch()).toHaveFocus();
    });

    it('lets go once it has handed focus over, so a later render leaves the page alone', () => {
        const options = { status: PerfOverlayStatus.READY, ...BLOCKS_FOLDED };
        const { rerender } = renderToolbar(options);
        pressEnterOnBlueprintButton(blockButton(OpGraphBlockAction.EXPAND));
        rerender(toolbarElement({ ...options, ...BLOCKS_OPEN }));
        expect(blockButton(OpGraphBlockAction.COLLAPSE)).toHaveFocus();

        blockButton(OpGraphBlockAction.COLLAPSE).blur();
        rerender(toolbarElement({ ...options, ...BLOCKS_OPEN, selectedOperationId: 2 }));

        expect(document.body).toHaveFocus();
    });

    describe('where the browser drops focus as the control is disabled', () => {
        beforeEach(dropFocusAsDisabled);

        it('gives focus back to the control once the build is over', () => {
            const options = { status: PerfOverlayStatus.READY };
            const { rerender } = renderToolbar(options);
            hideDeallocateSwitch().focus();

            rerender(toolbarElement({ ...options, isDisabled: true }));
            expect(document.body).toHaveFocus();
            rerender(toolbarElement(options));

            expect(hideDeallocateSwitch()).toHaveFocus();
        });

        it('hands focus from Expand all to Collapse all', () => {
            const options = { status: PerfOverlayStatus.READY, ...BLOCKS_FOLDED };
            const { rerender } = renderToolbar(options);
            const expand = blockButton(OpGraphBlockAction.EXPAND);
            expand.focus();
            const focusDuringBlur: (Element | null)[] = [];
            expand.addEventListener('focusout', () => focusDuringBlur.push(document.activeElement));

            rerender(toolbarElement({ ...options, ...BLOCKS_OPEN }));

            expect(focusDuringBlur).toEqual([document.body]);
            expect(blockButton(OpGraphBlockAction.COLLAPSE)).toHaveFocus();
        });
    });

    describe('when the reader moves on during the build', () => {
        const outside = document.createElement('button');

        beforeEach(() => {
            document.body.append(outside);
            return () => outside.remove();
        });

        const focusSwitchThroughBuild = () => {
            const options = { status: PerfOverlayStatus.READY };
            const view = renderToolbar(options);
            hideDeallocateSwitch().focus();
            startSlowBuild(view.rerender, options);
            return () => view.rerender(toolbarElement(options));
        };

        it('leaves focus where the reader moved it', () => {
            const endBuild = focusSwitchThroughBuild();
            outside.focus();

            endBuild();

            expect(outside).toHaveFocus();
        });

        it('leaves focus on the page once the reader has moved it and let it go again', () => {
            const endBuild = focusSwitchThroughBuild();
            outside.focus();
            outside.blur();

            endBuild();

            expect(document.body).toHaveFocus();
        });

        it('leaves focus on the page after a click', () => {
            const endBuild = focusSwitchThroughBuild();
            fireEvent.pointerDown(document.body);

            endBuild();

            expect(document.body).toHaveFocus();
        });

        it('leaves focus where the reader moved it when the control blurs towards it', () => {
            const options = { status: PerfOverlayStatus.READY };
            const { rerender } = renderToolbar(options);
            hideDeallocateSwitch().focus();
            rerender(toolbarElement({ ...options, isDisabled: true }));

            fireEvent.focusOut(hideDeallocateSwitch(), { relatedTarget: outside });
            outside.focus();
            rerender(toolbarElement(options));

            expect(outside).toHaveFocus();
        });

        it('leaves focus on the page after a click on something that stops the event', () => {
            const endBuild = focusSwitchThroughBuild();
            const swallowsClicks = document.createElement('div');
            swallowsClicks.addEventListener('pointerdown', (event) => event.stopPropagation());
            document.body.append(swallowsClicks);

            fireEvent.pointerDown(swallowsClicks);
            endBuild();
            swallowsClicks.remove();

            expect(document.body).toHaveFocus();
        });
    });

    it('does not pull focus back later to a control the build left unavailable', () => {
        const options = { status: PerfOverlayStatus.READY, selectedOperationId: 2, previousOperationId: 1 };
        const { rerender } = renderToolbar(options);
        screen.getByRole('button', { name: 'Center on operation 2' }).focus();
        startSlowBuild(rerender, options);

        // The build dropped the selected op, so Center has nothing to centre on.
        rerender(toolbarElement({ ...options, selectedOperationId: null, previousOperationId: null }));
        rerender(toolbarElement(options));

        expect(document.body).toHaveFocus();
    });

    // Pins node identity, not the let-go: the Center test above does that.
    it('does not move focus onto block buttons that come back as new nodes mid-build', () => {
        const options = { status: PerfOverlayStatus.READY, ...BLOCKS_MIXED };
        const { rerender } = renderToolbar(options);
        blockButton(OpGraphBlockAction.COLLAPSE).focus();
        startSlowBuild(rerender, options);

        rerender(toolbarElement({ ...options, hasBlocks: false, isDisabled: true }));
        rerender(toolbarElement({ ...options, isDisabled: true }));
        rerender(toolbarElement(options));

        expect(document.body).toHaveFocus();
    });

    it('stops listening for focusout once the toolbar unmounts', () => {
        const { container, unmount } = renderToolbar({ status: PerfOverlayStatus.READY });
        const removeEventListener = vi.spyOn(
            container.querySelector('.op-graph-toolbar') as HTMLElement,
            'removeEventListener',
        );

        unmount();

        expect(removeEventListener).toHaveBeenCalledWith('focusout', expect.any(Function));
    });

    it('gives focus back to the same control after a second build', () => {
        const options = { status: PerfOverlayStatus.READY };
        const { rerender } = renderToolbar(options);
        hideDeallocateSwitch().focus();

        startSlowBuild(rerender, options);
        rerender(toolbarElement(options));
        startSlowBuild(rerender, options);
        rerender(toolbarElement(options));

        expect(hideDeallocateSwitch()).toHaveFocus();
    });

    // Where the browser takes focus off the disabled control only after the toolbar has let it go.
    describe('when the disabled control blurs after its hold has ended', () => {
        it('leaves focus on the page when a control let go of with no build running is enabled again', () => {
            const options = { status: PerfOverlayStatus.READY, selectedOperationId: 2, previousOperationId: 1 };
            const { rerender } = renderToolbar(options);
            pressEnterOnBlueprintButton(screen.getByRole('button', { name: 'Go to previous operation 1' }));

            // Previous disables itself on the first operation and has no partner, so the hold ends at once.
            rerender(toolbarElement({ ...options, selectedOperationId: 1, previousOperationId: null }));
            dropFocusFromUnfocusable();
            rerender(toolbarElement(options));

            expect(document.body).toHaveFocus();
        });

        it('leaves focus on the page when a click mid-build cancelled the hold', () => {
            const options = { status: PerfOverlayStatus.READY };
            const { rerender } = renderToolbar(options);
            hideDeallocateSwitch().focus();
            rerender(toolbarElement({ ...options, isDisabled: true }));

            fireEvent.pointerDown(document.body);
            dropFocusFromUnfocusable();
            rerender(toolbarElement(options));

            expect(document.body).toHaveFocus();
        });

        it('leaves focus on the page when the toolbar renders between the click and the blur', () => {
            const options = { status: PerfOverlayStatus.READY };
            const { rerender } = renderToolbar(options);
            hideDeallocateSwitch().focus();
            rerender(toolbarElement({ ...options, isDisabled: true }));

            fireEvent.pointerDown(document.body);
            rerender(toolbarElement({ ...options, isDisabled: true, groupingBlockCount: 3 }));
            dropFocusFromUnfocusable();
            rerender(toolbarElement(options));

            expect(document.body).toHaveFocus();
        });
    });

    it('keeps every control from acting mid-build, the one holding focus included', () => {
        const onGroupingChange = vi.fn();
        const onCollapseAllBlocks = vi.fn();
        const options = { status: PerfOverlayStatus.READY, onGroupingChange, onCollapseAllBlocks, ...BLOCKS_MIXED };
        const { rerender } = renderToolbar(options);
        groupByLayers().focus();
        rerender(toolbarElement({ ...options, isDisabled: true }));

        for (const button of [groupByLayers(), blockButton(OpGraphBlockAction.COLLAPSE)]) {
            pressEnterOnBlueprintButton(button);
            fireEvent.click(button);
        }

        expect(onGroupingChange).not.toHaveBeenCalled();
        expect(onCollapseAllBlocks).not.toHaveBeenCalled();
        // jsdom toggles a disabled checkbox for a synthetic click, so the switch is held to what stops a real one.
        expect(hideDeallocateSwitch()).toBeDisabled();
    });

    it('keeps Expand all from acting once every block is open', () => {
        const onExpandAllBlocks = vi.fn();
        renderToolbar({ status: PerfOverlayStatus.READY, onExpandAllBlocks, ...BLOCKS_OPEN });

        pressEnterOnBlueprintButton(blockButton(OpGraphBlockAction.EXPAND));
        fireEvent.click(blockButton(OpGraphBlockAction.EXPAND));

        expect(onExpandAllBlocks).not.toHaveBeenCalled();
    });
});
