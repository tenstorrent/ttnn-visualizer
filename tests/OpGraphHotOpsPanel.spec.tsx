// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Provider, createStore } from 'jotai';

import OpGraphHotOpsPanel from '../src/components/operation-graph/OpGraphHotOpsPanel';
import { buildHotOpRows } from '../src/components/operation-graph/opGraphHotOps';
import { buildOpGraphPerfOverlay, getPerfColorForNs } from '../src/components/operation-graph/opGraphPerfOverlay';
import { HOT_OPS_SETTINGS_STORAGE_KEY, HOT_OPS_TITLE } from '../src/definitions/HotOps';
import { NO_PERF_DATA_LABEL } from '../src/definitions/PerfOverlayStatus';
import { formatDuration } from '../src/functions/formatting';
import type { PerfOverlaySource } from '../src/functions/perfOverlay';
import { dropFocusFromUnfocusable, ignoreFocusOnUnfocusable } from './helpers/focusFixup';

// Twelve linked ops, so the default top 10 has something to leave out; op N takes N µs.
const LINKED_IDS = Array.from({ length: 12 }, (_, index) => index + 1);
const PERF_ROWS: PerfOverlaySource[] = LINKED_IDS.map((id) => ({ id, device_time: id }));

interface RenderPanelOptions {
    graphOperationIds?: number[];
    selectedOperationId?: number | null;
    onSelectOperation?: (operationId: number) => void;
}

const rowsFor = (graphOperationIds: number[]) => {
    const overlay = buildOpGraphPerfOverlay(PERF_ROWS, true, graphOperationIds);
    const names = new Map(graphOperationIds.map((id) => [id, `op_${id}`]));
    return { overlay, rows: buildHotOpRows(overlay, graphOperationIds, names) };
};

const renderPanel = ({
    graphOperationIds = LINKED_IDS,
    selectedOperationId = null,
    onSelectOperation = vi.fn(),
}: RenderPanelOptions = {}) => {
    const store = createStore();
    // The view owns the selection and the build, so a test hands the panel what it would.
    const state = { selected: selectedOperationId, isInert: false, ...rowsFor(graphOperationIds) };
    const panel = () => (
        <Provider store={store}>
            <OpGraphHotOpsPanel
                rows={state.rows}
                linkedOpCount={state.overlay.linkedOpCount}
                totalNs={state.overlay.totalNs}
                minNs={state.overlay.minNs}
                maxNs={state.overlay.maxNs}
                selectedOperationId={state.selected}
                onSelectOperation={onSelectOperation}
                isInert={state.isInert}
            />
        </Provider>
    );
    const { rerender, unmount } = render(panel());
    const setInert = (isInert: boolean) => {
        state.isInert = isInert;
        rerender(panel());
    };
    return {
        overlay: state.overlay,
        unmount,
        select: (operationId: number | null) => {
            state.selected = operationId;
            rerender(panel());
        },
        setInert,
        // A build past the spinner delay, once the browser has taken focus off the inert list.
        goInert: () => {
            setInert(true);
            dropFocusFromUnfocusable();
        },
        // A build landing: the new graph's rows arrive in the same render that ends the build.
        land: (nextGraphOperationIds: number[]) => {
            Object.assign(state, { isInert: false }, rowsFor(nextGraphOperationIds));
            rerender(panel());
        },
    };
};

const listedIds = () =>
    Array.from(document.querySelectorAll('.op-graph-hot-ops-id'), (cell) => Number(cell.textContent));

const rowFor = (operationId: number) => screen.getByTitle(`${operationId} op_${operationId}`);

const choose = (label: string) => fireEvent.click(screen.getByText(label));

afterEach(() => {
    cleanup();
    sessionStorage.clear();
});

describe('OpGraphHotOpsPanel rows', () => {
    it('lists the slowest ten by default', () => {
        renderPanel();

        expect(listedIds()).toEqual([12, 11, 10, 9, 8, 7, 6, 5, 4, 3]);
        expect(screen.getByRole('heading', { name: 'Slowest operations' })).toBeInTheDocument();
    });

    it('gives each op its rank, name, duration and share of the total', () => {
        renderPanel();

        // 12 µs of the 78 µs the twelve ops add up to.
        const row = within(rowFor(12));
        expect(row.getByText('1')).toHaveClass('op-graph-hot-ops-rank');
        expect(row.getByText('op_12')).toBeInTheDocument();
        expect(row.getByText(formatDuration(12_000))).toBeInTheDocument();
        expect(row.getByText('15.4%')).toBeInTheDocument();
    });

    it('colours each swatch where its duration sits on the legend', () => {
        const { overlay } = renderPanel();

        const swatch = rowFor(9).querySelector<HTMLElement>('.op-graph-hot-ops-swatch')!;
        const probe = document.createElement('div');
        probe.style.backgroundColor = getPerfColorForNs(9_000, overlay.minNs, overlay.maxNs);
        expect(swatch.style.backgroundColor).toBe(probe.style.backgroundColor);
    });

    it('selects the op a row names', () => {
        const onSelectOperation = vi.fn();
        renderPanel({ onSelectOperation });

        fireEvent.click(rowFor(10));

        expect(onSelectOperation).toHaveBeenCalledWith(10);
    });

    it('marks the selected op', () => {
        renderPanel({ selectedOperationId: 11 });

        expect(rowFor(11)).toHaveAttribute('aria-current', 'true');
        expect(rowFor(12)).not.toHaveAttribute('aria-current');
    });

    // The details open below the list and shorten it, which can hide the row just clicked. #2087
    describe('when the selection shortens the list', () => {
        const box = (top: number, bottom: number) => ({ top, bottom }) as DOMRect;

        // The list now ends 200 px down, and the given op's row sits 50 px past that.
        const shortenUnder = (operationId: number) => {
            const list = document.querySelector<HTMLElement>('.op-graph-hot-ops-list')!;
            vi.spyOn(list, 'getBoundingClientRect').mockReturnValue(box(0, 200));
            vi.spyOn(rowFor(operationId), 'getBoundingClientRect').mockReturnValue(box(230, 250));
            return list;
        };

        // Enter or Space on a focused button arrives as a click with no pointer detail.
        it.each([
            ['clicked', 1],
            ['activated from the keyboard', 0],
        ])('scrolls the row just %s back into view, and no further', (_, detail) => {
            const { select } = renderPanel();
            const list = shortenUnder(5);

            fireEvent.click(rowFor(5), { detail });
            select(5);

            expect(list.scrollTop).toBe(50);
        });

        it('leaves the list alone for a selection made on the graph', () => {
            const { select } = renderPanel();
            const list = shortenUnder(5);

            select(5);

            expect(list.scrollTop).toBe(0);
        });

        it('leaves the list alone when the selection settles on a row other than the one clicked', () => {
            const { select } = renderPanel();
            const list = shortenUnder(5);
            vi.spyOn(rowFor(7), 'getBoundingClientRect').mockReturnValue(box(260, 280));

            fireEvent.click(rowFor(5));
            select(7);

            expect(list.scrollTop).toBe(0);
        });

        it('leaves the list alone when the row clicked is still in view', () => {
            const { select } = renderPanel();
            const list = shortenUnder(5);
            list.scrollTop = 40;
            vi.spyOn(rowFor(5), 'getBoundingClientRect').mockReturnValue(box(100, 120));

            fireEvent.click(rowFor(5));
            select(5);

            expect(list.scrollTop).toBe(40);
        });
    });

    // The graph rebuilding: the list stays, scroll and all, but nothing in it may act. #2088
    it('goes inert while the graph rebuilds, on the same list', () => {
        const { setInert } = renderPanel();
        const section = screen.getByRole('region', { name: 'Slowest operations' });
        const list = within(section).getByRole('list');
        expect(section).not.toHaveAttribute('inert');
        list.scrollTop = 40;

        setInert(true);
        expect(section).toHaveAttribute('inert');
        expect(within(section).getByRole('list')).toBe(list);

        setInert(false);
        expect(section).not.toHaveAttribute('inert');
        expect(within(section).getByRole('list')).toBe(list);
        expect(list.scrollTop).toBe(40);
    });
});

// The list goes inert for a build past the spinner delay, which takes focus off it. #2142
describe('OpGraphHotOpsPanel focus through a build (#2142)', () => {
    beforeEach(ignoreFocusOnUnfocusable);

    const outsideButton = () => {
        const button = document.body.appendChild(document.createElement('button'));
        onTestFinished(() => button.remove());
        return button;
    };

    const list = () => within(screen.getByRole('region', { name: HOT_OPS_TITLE })).getByRole('list');

    it('puts focus back on the row that had it once the build lands', () => {
        const { goInert, setInert } = renderPanel();
        rowFor(5).focus();

        goInert();
        expect(document.body).toHaveFocus();

        setInert(false);
        expect(rowFor(5)).toHaveFocus();
    });

    it('puts focus back without scrolling, so the list keeps its scroll (#2088)', () => {
        const { goInert, setInert } = renderPanel();
        rowFor(5).focus();
        goInert();

        setInert(false);

        expect(HTMLElement.prototype.focus).toHaveBeenLastCalledWith({ preventScroll: true });
    });

    it('puts focus back on the same row when the build moves it', () => {
        const { goInert, land } = renderPanel();
        rowFor(5).focus();
        goInert();

        // Without op 12, op 5 moves up a place.
        land(LINKED_IDS.filter((id) => id !== 12));

        expect(listedIds().indexOf(5)).toBe(6);
        expect(rowFor(5)).toHaveFocus();
    });

    it('puts focus back on a control that had it', () => {
        const { goInert, setInert } = renderPanel();
        const mark = screen.getByRole('checkbox', { name: 'Mark on graph' });
        mark.focus();

        goInert();
        setInert(false);

        expect(mark).toHaveFocus();
    });

    it('moves focus to the row that takes its place when the build drops its op', () => {
        const { goInert, land } = renderPanel();
        rowFor(10).focus();
        goInert();

        land(LINKED_IDS.filter((id) => id !== 10));

        expect(listedIds().slice(0, 3)).toEqual([12, 11, 9]);
        expect(rowFor(9)).toHaveFocus();
    });

    it('moves focus to the row in its place when the build lands before the browser drops focus', () => {
        const { setInert, land } = renderPanel();
        rowFor(10).focus();
        setInert(true);

        land(LINKED_IDS.filter((id) => id !== 10));

        expect(rowFor(9)).toHaveFocus();
    });

    it('moves focus to the new last row when the build drops the last one', () => {
        const { goInert, land } = renderPanel({ graphOperationIds: [1, 2, 3] });
        rowFor(1).focus();
        goInert();

        land([2, 3]);

        expect(rowFor(2)).toHaveFocus();
    });

    it('moves focus to the list, which is named for the panel, when the build leaves it no rows', () => {
        const { goInert, land } = renderPanel();
        rowFor(12).focus();
        goInert();

        land([]);

        expect(listedIds()).toEqual([]);
        expect(list()).toHaveFocus();
        expect(list()).toHaveAccessibleName(HOT_OPS_TITLE);
    });

    it('moves focus to the list when the control that had it goes with the build', () => {
        // Op 40 has no perf data, so the hide checkbox is offered until the build drops it.
        const { goInert, land } = renderPanel({ graphOperationIds: [...LINKED_IDS, 40] });
        screen.getByLabelText('Hide ops without perf data').focus();
        goInert();

        land(LINKED_IDS);

        expect(screen.queryByLabelText('Hide ops without perf data')).not.toBeInTheDocument();
        expect(list()).toHaveFocus();
    });

    it('puts focus back on the list when the list itself had it', () => {
        const { goInert, land } = renderPanel({ graphOperationIds: [] });
        list().focus();
        goInert();

        land(LINKED_IDS);

        expect(listedIds()).toHaveLength(10);
        expect(list()).toHaveFocus();
    });

    it('leaves focus the reader moved elsewhere during the build', () => {
        const { goInert, setInert } = renderPanel();
        const outside = outsideButton();
        rowFor(5).focus();
        goInert();

        outside.focus();
        setInert(false);

        expect(outside).toHaveFocus();
    });

    it('leaves focus on the page when the reader moved elsewhere and that control went before the build landed', () => {
        const { goInert, setInert } = renderPanel();
        const outside = outsideButton();
        rowFor(5).focus();
        goInert();

        outside.focus();
        outside.remove();
        setInert(false);

        expect(document.body).toHaveFocus();
    });

    it('leaves focus on the page after a click during the build', () => {
        const { goInert, setInert } = renderPanel();
        rowFor(5).focus();
        goInert();

        fireEvent.pointerDown(document.body);
        setInert(false);

        expect(document.body).toHaveFocus();
    });

    it('holds focus through the next build after a click let one go', () => {
        const { goInert, setInert } = renderPanel();
        rowFor(5).focus();
        goInert();
        fireEvent.pointerDown(document.body);
        setInert(false);
        expect(document.body).toHaveFocus();

        rowFor(7).focus();
        goInert();
        setInert(false);

        expect(rowFor(7)).toHaveFocus();
    });

    it.each<[string, () => HTMLElement]>([
        ['the page', () => document.body],
        [
            'a control outside the list',
            () => {
                const outside = outsideButton();
                outside.focus();
                return outside;
            },
        ],
    ])('leaves focus on %s when the list had none before the build', (_, focusElsewhere) => {
        const { setInert } = renderPanel();
        const focused = focusElsewhere();

        setInert(true);
        setInert(false);

        expect(focused).toHaveFocus();
    });

    it.each<[string, (view: ReturnType<typeof renderPanel>) => void]>([
        ['the build lands', ({ setInert }) => setInert(false)],
        ['the list unmounts mid-build', ({ unmount }) => unmount()],
    ])('stops watching for clicks and focus moves once %s', (_, end) => {
        const addListener = vi.spyOn(document, 'addEventListener');
        const removeListener = vi.spyOn(document, 'removeEventListener');
        onTestFinished(() => {
            addListener.mockRestore();
            removeListener.mockRestore();
        });
        const view = renderPanel();
        view.setInert(true);
        const watches = ['pointerdown', 'focusin'].map((watched) =>
            addListener.mock.calls.find(([type, , options]) => type === watched && options === true),
        );
        expect(watches).not.toContain(undefined);

        end(view);

        watches.forEach((watch) => expect(removeListener).toHaveBeenCalledWith(watch?.[0], watch?.[1], true));
    });
});

describe('OpGraphHotOpsPanel controls', () => {
    it('names each control group and marks its current choice', () => {
        renderPanel();

        const rowsToShow = screen.getByRole('radiogroup', { name: 'Rows to show' });
        const sortOrder = screen.getByRole('radiogroup', { name: 'Sort order' });
        expect(within(rowsToShow).getByRole('radio', { name: 'Top 10' })).toHaveAttribute('aria-checked', 'true');
        expect(within(sortOrder).getByRole('radio', { name: 'Slowest first' })).toHaveAttribute('aria-checked', 'true');

        choose('By ID');

        expect(within(sortOrder).getByRole('radio', { name: 'By ID' })).toHaveAttribute('aria-checked', 'true');
    });

    it('shows every linked op under All', () => {
        renderPanel();

        choose('All');

        expect(listedIds()).toHaveLength(12);
    });

    it('orders the kept ops by id', () => {
        renderPanel();

        choose('Top 25');
        choose('By ID');

        expect(listedIds()).toEqual(LINKED_IDS);
    });

    it('offers to show ops without perf data only when the graph has some', () => {
        renderPanel();

        expect(screen.queryByLabelText('Hide ops without perf data')).not.toBeInTheDocument();
    });

    it('lists ops without perf data last once they are no longer hidden', () => {
        renderPanel({ graphOperationIds: [...LINKED_IDS, 40, 30] });
        choose('All');

        fireEvent.click(screen.getByLabelText('Hide ops without perf data'));

        expect(listedIds().slice(-2)).toEqual([30, 40]);
        expect(within(rowFor(40)).getByText(NO_PERF_DATA_LABEL)).toBeInTheDocument();
        expect(rowFor(40).querySelector<HTMLElement>('.op-graph-hot-ops-swatch')?.style.backgroundColor).toBe('');
    });

    it('opens with the settings the session left', () => {
        sessionStorage.setItem(
            HOT_OPS_SETTINGS_STORAGE_KEY,
            JSON.stringify({ limit: 25, sort: 'operationId', hideUnlinked: true }),
        );

        renderPanel();

        expect(listedIds()).toEqual(LINKED_IDS);
    });

    it('opens on the defaults when the stored settings are unreadable', () => {
        sessionStorage.setItem(HOT_OPS_SETTINGS_STORAGE_KEY, 'null');

        renderPanel();

        expect(listedIds()).toEqual([12, 11, 10, 9, 8, 7, 6, 5, 4, 3]);
    });

    it('offers to mark the listed ops on the graph, off until asked (#2085)', () => {
        renderPanel();
        const mark = screen.getByRole('checkbox', { name: 'Mark on graph' });
        expect(mark).not.toBeChecked();

        fireEvent.click(mark);

        expect(mark).toBeChecked();
        expect(JSON.parse(sessionStorage.getItem(HOT_OPS_SETTINGS_STORAGE_KEY) ?? '{}')).toMatchObject({
            markOnGraph: true,
        });
    });

    it('turns marking back off, and keeps that for the session', () => {
        renderPanel();
        const mark = screen.getByRole('checkbox', { name: 'Mark on graph' });

        fireEvent.click(mark);
        fireEvent.click(mark);

        expect(mark).not.toBeChecked();
        expect(JSON.parse(sessionStorage.getItem(HOT_OPS_SETTINGS_STORAGE_KEY) ?? '{}')).toMatchObject({
            markOnGraph: false,
        });
    });

    it('keeps its settings for the browser session', () => {
        renderPanel();

        choose('Top 100');
        choose('By ID');

        expect(JSON.parse(sessionStorage.getItem(HOT_OPS_SETTINGS_STORAGE_KEY) ?? '{}')).toMatchObject({
            limit: 100,
            sort: 'operationId',
        });
    });
});
