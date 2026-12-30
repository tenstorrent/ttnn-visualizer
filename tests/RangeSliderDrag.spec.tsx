// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * The footer sliders commit each drag step inside a transition, so the handle can move before the
 * views it filters have re-rendered. Views must still follow the drag rather than wait for the
 * release: the drag cases drive a handle with arrow keys, which fire `onChange` on keydown and
 * `onRelease` only on keyup. Other cases type into the min and max inputs, which commit on blur or
 * Enter, including while a track's report reloads, and check that a report comparison disables the
 * performance controls. A value entered with Enter that is not what was typed carries a note until the
 * next keystroke, blur, drag, track reload or disabling route. A track of one id, which Blueprint's slider
 * cannot place, gets a label in the slider's place. All read the committed range from a probe outside the
 * slider.
 */

import '@testing-library/jest-dom/vitest';
import { Classes } from '@blueprintjs/core';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useAtomValue, useSetAtom } from 'jotai';
import { useEffect } from 'react';
import { useNavigate } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Range from '../src/components/RangeSlider';
import ROUTES from '../src/definitions/Routes';
import { getClampedNote, getKeptNote, getNotWholeNumberNote } from '../src/definitions/RangeValueNote';
import {
    comparisonPerformanceReportListAtom,
    selectedOperationRangeAtom,
    selectedPerformanceRangeAtom,
} from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';
import { installCapturingResizeObserver } from './helpers/capturingResizeObserver';

// Range copies these into state from effects keyed on their identity, so each must be stable
const { mocks } = vi.hoisted(() => {
    const perfIds = Array.from({ length: 10 }, (_, index) => index + 1);

    return {
        mocks: {
            performanceRange: [1, 10] as [number, number] | null,
            operationRange: null as [number, number] | null,
            operations: undefined as { id: number; name: string }[] | undefined,
            deviceOperations: [] as unknown[],
            opToPerfIds: [] as { opId: number; perfId: string | undefined }[],
            performanceReport: { report: perfIds.map((id) => ({ id: String(id), raw_op_code: `Op${id}` })) },
            linkedOpToPerfIds: perfIds.map((id) => ({ opId: id + 9, perfId: String(id) })),
        },
    };
});

vi.mock('../src/hooks/useAPI', () => ({
    useGetClusterDescription: () => ({ error: null }),
    useGetDeviceOperationListPerf: () => mocks.deviceOperations,
    useOpToPerfIdFiltered: () => mocks.opToPerfIds,
    useOperationListRange: () => mocks.operationRange,
    useOperationSummaries: () => ({ data: mocks.operations }),
    usePerformanceRange: () => mocks.performanceRange,
    usePerformanceReport: () => ({ data: mocks.performanceReport, error: null }),
}));

// The range objects the probe last rendered, for cases that check their identity
const probedRanges: Record<'performance' | 'operation', unknown> = { performance: null, operation: null };

function RangeProbe() {
    const performanceRange = useAtomValue(selectedPerformanceRangeAtom);
    const operationRange = useAtomValue(selectedOperationRangeAtom);

    useEffect(() => {
        probedRanges.performance = performanceRange;
        probedRanges.operation = operationRange;
    }, [performanceRange, operationRange]);

    return (
        <>
            <p>{`performance: ${performanceRange?.join('-') ?? 'none'}`}</p>
            <p>{`operation: ${operationRange?.join('-') ?? 'none'}`}</p>
        </>
    );
}

// Writes the performance range the way a view outside the slider can (`Performance.tsx` resets it)
function RangeWriter() {
    const setPerformanceRange = useSetAtom(selectedPerformanceRangeAtom);

    return (
        <button
            type='button'
            onClick={() => setPerformanceRange([3, 7])}
        >
            Write performance range
        </button>
    );
}

// Starts and ends a report comparison the way the comparison selectors on the Performance route do
function ComparisonWriter() {
    const setComparisonReportList = useSetAtom(comparisonPerformanceReportListAtom);

    return (
        <>
            <button
                type='button'
                onClick={() => setComparisonReportList(['other-report'])}
            >
                Start comparison
            </button>
            <button
                type='button'
                onClick={() => setComparisonReportList(null)}
            >
                End comparison
            </button>
        </>
    );
}

// An operation's details disable the inputs of both tracks
function RouteChanger() {
    const navigate = useNavigate();

    return (
        <>
            <button
                type='button'
                onClick={() => navigate(`${ROUTES.OPERATIONS}/12`)}
            >
                Open operation details
            </button>
            <button
                type='button'
                onClick={() => navigate(-1)}
            >
                Go back
            </button>
        </>
    );
}

const renderRange = (route: string = ROUTES.PERFORMANCE) => {
    const tree = () => (
        <TestProviders initialEntries={[route]}>
            <Range />
            <RangeProbe />
            <RangeWriter />
            <ComparisonWriter />
            <RouteChanger />
        </TestProviders>
    );
    const view = render(tree());

    // Sets a track's range, null while its report reloads, and renders the footer again
    const reload = (range: 'performanceRange' | 'operationRange', value: [number, number] | null = null) => {
        mocks[range] = value;
        view.rerender(tree());
    };

    return { ...view, reload };
};

const mockLinkedReports = (
    mapping: typeof mocks.opToPerfIds = mocks.linkedOpToPerfIds,
    operationRange: [number, number] = [10, 19],
) => {
    mocks.operationRange = operationRange;
    mocks.deviceOperations = mapping;
    mocks.opToPerfIds = mapping;
};

// Types a value and presses Enter, which commits it
const enterValue = (input: HTMLElement, value: string) => {
    fireEvent.change(input, { target: { value } });
    fireEvent.keyDown(input, { key: 'Enter' });
};

const getPerformanceMinHandle = () => screen.getByRole('slider', { name: 'Performance min range handle' });
const getOperationMinHandle = () => screen.getByRole('slider', { name: 'Operation min range handle' });
// Ranges are not applied to comparison reports, so every one of these is disabled while one is shown
const getPerformanceControls = () => [
    screen.getByLabelText('Performance min value'),
    screen.getByLabelText('Performance max value'),
    screen.getByRole('button', { name: 'Reset performance range' }),
];

// Ops 10 to 19 map to perf ids 1 to 10, with gaps where a test needs the nearest-match fallback
const buildMapping = (opIds: number[]) => opIds.map((opId) => ({ opId, perfId: String(opId - 9) }));

// Ops 0 to 9 belong to perf ids 1 to 10, as a device-op-level graph capture numbers its ops from 0
const mappingFromOpZero = Array.from({ length: 10 }, (_, opId) => ({ opId, perfId: String(opId + 1) }));

// Parses as Infinity: past the largest finite number, about 1.8e308
const TOO_LONG = '9'.repeat(309);
// Finite, but the first whole number past those a number holds exactly
const UNSAFE = String(Number.MAX_SAFE_INTEGER + 1);

beforeEach(() => {
    installCapturingResizeObserver();
    mocks.performanceRange = [1, 10];
    mocks.operationRange = null;
    mocks.operations = undefined;
    mocks.deviceOperations = [];
    mocks.opToPerfIds = [];
});

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

it('commits each drag step before the handle is released', async () => {
    renderRange();

    const handle = await screen.findByRole('slider', { name: 'Performance min range handle' });

    fireEvent.keyDown(handle, { key: 'ArrowRight' });

    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '2');
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();

    fireEvent.keyDown(getPerformanceMinHandle(), { key: 'ArrowRight' });
    fireEvent.keyDown(getPerformanceMinHandle(), { key: 'ArrowRight' });

    // Still mid-drag: no keyup yet, so no `onRelease`
    expect(await screen.findByText('performance: 4-10')).toBeInTheDocument();
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '4');
});

it('keeps the handle where it was released', async () => {
    renderRange();

    const handle = await screen.findByRole('slider', { name: 'Performance min range handle' });

    fireEvent.keyDown(handle, { key: 'ArrowRight' });
    fireEvent.keyDown(getPerformanceMinHandle(), { key: 'ArrowRight' });
    fireEvent.keyUp(getPerformanceMinHandle(), { key: 'ArrowRight' });

    expect(await screen.findByText('performance: 3-10')).toBeInTheDocument();
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '3');
});

it('shows the new track’s selection, not the stale drag copy, when the track changes', async () => {
    const { reload } = renderRange();

    const handle = await screen.findByRole('slider', { name: 'Performance min range handle' });

    fireEvent.keyDown(handle, { key: 'ArrowRight' });
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();

    // A new report narrows the track mid-drag; Range resets the selection to it
    reload('performanceRange', [5, 8]);

    expect(await screen.findByText('performance: 5-8')).toBeInTheDocument();
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '5');
});

it('carries a performance drag onto a linked memory report’s operation range', async () => {
    mockLinkedReports();

    renderRange();

    const handle = await screen.findByRole('slider', { name: 'Performance min range handle' });

    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();

    fireEvent.keyDown(handle, { key: 'ArrowRight' });

    // Perf id 2 belongs to op 11 in the mapping
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();
    expect(await screen.findByText('operation: 11-19')).toBeInTheDocument();
});

it('shows the reset range when Reset is pressed mid-drag', async () => {
    renderRange();

    fireEvent.keyDown(await screen.findByRole('slider', { name: 'Performance min range handle' }), {
        key: 'ArrowRight',
    });
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();

    // No keyup: the drag is never released
    fireEvent.click(screen.getByRole('button', { name: 'Reset performance range' }));

    expect(await screen.findByText('performance: 1-10')).toBeInTheDocument();
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '1');
    expect(screen.getByLabelText('Performance min value')).toHaveValue('1');
});

it('releases the drag when focus leaves the handle before keyup', async () => {
    renderRange();

    const handle = await screen.findByRole('slider', { name: 'Performance min range handle' });

    fireEvent.keyDown(handle, { key: 'ArrowRight' });
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();

    fireEvent.focusOut(getPerformanceMinHandle());
    fireEvent.click(screen.getByRole('button', { name: 'Write performance range' }));

    expect(await screen.findByText('performance: 3-7')).toBeInTheDocument();
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '3');
});

it('applies a typed value after a drag to the handle and the views', async () => {
    renderRange();

    const handle = await screen.findByRole('slider', { name: 'Performance min range handle' });

    fireEvent.keyDown(handle, { key: 'ArrowRight' });
    fireEvent.keyUp(getPerformanceMinHandle(), { key: 'ArrowRight' });
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Performance min value'), '5');

    expect(await screen.findByText('performance: 5-10')).toBeInTheDocument();
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '5');
});

it('carries an operation drag onto the linked performance range', async () => {
    mockLinkedReports();

    renderRange(ROUTES.OPERATIONS);

    const handle = await screen.findByRole('slider', { name: 'Operation min range handle' });

    fireEvent.keyDown(handle, { key: 'ArrowRight' });

    // Op 11 belongs to perf id 2 in the mapping
    expect(await screen.findByText('operation: 11-19')).toBeInTheDocument();
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();
});

it('snaps a linked operation with no exact match to the nearest mapped op', async () => {
    // Ops 11 and 12 have no perf row
    const mapping = buildMapping([10, 13, 14, 15, 16, 17, 18, 19]);

    mockLinkedReports(mapping);

    renderRange(ROUTES.OPERATIONS);

    fireEvent.keyDown(await screen.findByRole('slider', { name: 'Operation min range handle' }), {
        key: 'ArrowRight',
    });
    expect(await screen.findByText('operation: 11-19')).toBeInTheDocument();

    fireEvent.keyDown(getOperationMinHandle(), { key: 'ArrowRight' });

    // Op 12 is nearest to op 13, whose perf id is 4
    expect(await screen.findByText('operation: 12-19')).toBeInTheDocument();
    expect(await screen.findByText('performance: 4-10')).toBeInTheDocument();
});

it('uses the first perf id when an op appears more than once in the mapping', async () => {
    const mapping = [{ opId: 10, perfId: '3' }, { opId: 10, perfId: '5' }, ...buildMapping([11, 12, 13, 19])];

    mockLinkedReports(mapping);

    renderRange(ROUTES.OPERATIONS);

    const handle = await screen.findByRole('slider', { name: 'Operation min range handle' });

    fireEvent.keyDown(handle, { key: 'ArrowRight' });
    expect(await screen.findByText('operation: 11-19')).toBeInTheDocument();

    fireEvent.keyDown(getOperationMinHandle(), { key: 'ArrowLeft' });

    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();
    expect(await screen.findByText('performance: 3-10')).toBeInTheDocument();
});

it('carries a typed performance value onto the linked operation range', async () => {
    mockLinkedReports();

    renderRange();
    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Performance min value'), '5');

    // Perf id 5 belongs to op 14
    expect(await screen.findByText('performance: 5-10')).toBeInTheDocument();
    expect(await screen.findByText('operation: 14-19')).toBeInTheDocument();
});

it('carries a typed operation value onto the linked performance range', async () => {
    mockLinkedReports();

    renderRange(ROUTES.OPERATIONS);
    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Operation min value'), '12');

    // Op 12 belongs to perf id 3
    expect(await screen.findByText('operation: 12-19')).toBeInTheDocument();
    expect(await screen.findByText('performance: 3-10')).toBeInTheDocument();
});

it('carries only the committed operation value onto the linked performance range', async () => {
    mockLinkedReports();

    renderRange(ROUTES.OPERATIONS);

    const input = await screen.findByLabelText('Operation min value');

    enterValue(input, '12');
    // Op 12 belongs to perf id 3
    expect(await screen.findByText('performance: 3-10')).toBeInTheDocument();

    // The 1 of a 15 is below the track, and would carry its start, perf id 1, onto the performance range
    fireEvent.change(input, { target: { value: '1' } });
    expect(screen.getByText('operation: 12-19')).toBeInTheDocument();
    expect(screen.getByText('performance: 3-10')).toBeInTheDocument();

    enterValue(input, '15');

    // Op 15 belongs to perf id 6
    expect(await screen.findByText('operation: 15-19')).toBeInTheDocument();
    expect(await screen.findByText('performance: 6-10')).toBeInTheDocument();
});

it('carries a typed performance value that pushes the max onto both ends of the linked operation range', async () => {
    mockLinkedReports();

    renderRange();

    enterValue(await screen.findByLabelText('Performance max value'), '3');
    // Perf id 3 belongs to op 12
    expect(await screen.findByText('operation: 10-12')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Performance min value'), '8');

    // Perf id 8 belongs to op 17
    expect(await screen.findByText('performance: 8-8')).toBeInTheDocument();
    expect(await screen.findByText('operation: 17-17')).toBeInTheDocument();
});

it('carries a typed performance value onto op 0 of a linked report that numbers its ops from 0', async () => {
    mockLinkedReports(mappingFromOpZero, [0, 9]);

    renderRange();
    expect(await screen.findByText('operation: 0-9')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Performance min value'), '5');
    expect(await screen.findByText('operation: 4-9')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Performance min value'), '1');
    expect(await screen.findByText('operation: 0-9')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Performance max value'), '1');
    expect(await screen.findByText('operation: 0-0')).toBeInTheDocument();
});

it('carries a typed op 0 onto the linked performance range', async () => {
    mockLinkedReports(mappingFromOpZero, [0, 9]);

    renderRange(ROUTES.OPERATIONS);

    enterValue(await screen.findByLabelText('Operation min value'), '3');
    // Op 3 belongs to perf id 4
    expect(await screen.findByText('performance: 4-10')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Operation min value'), '0');

    expect(await screen.findByText('operation: 0-9')).toBeInTheDocument();
    expect(await screen.findByText('performance: 1-10')).toBeInTheDocument();
});

it('carries a typed performance value onto the linked operation range as clamped', async () => {
    mockLinkedReports();
    // A signpost window can narrow the performance track to part of the linked report
    mocks.performanceRange = [1, 5];

    renderRange();

    enterValue(await screen.findByLabelText('Performance max value'), '3');
    // Perf id 3 belongs to op 12
    expect(await screen.findByText('operation: 10-12')).toBeInTheDocument();

    enterValue(screen.getByLabelText('Performance max value'), '99');

    // The track's end, perf id 5, belongs to op 14, where an unclamped 99 would carry the max to op 19
    expect(await screen.findByText('operation: 10-14')).toBeInTheDocument();
    expect(screen.getByText('performance: 1-5')).toBeInTheDocument();
});

it('leaves the linked operation range alone when a view outside the slider writes the performance range', async () => {
    mockLinkedReports();

    renderRange();
    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Write performance range' }));

    expect(await screen.findByText('performance: 3-7')).toBeInTheDocument();
    expect(screen.getByText('operation: 10-19')).toBeInTheDocument();
});

it('carries nothing over while the memory report is not linked', async () => {
    // No deviceOperations, so the reports are unlinked: mockLinkedReports() would defeat the case
    mocks.operationRange = [10, 19];
    mocks.opToPerfIds = mocks.linkedOpToPerfIds;

    renderRange();
    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();

    fireEvent.keyDown(getPerformanceMinHandle(), { key: 'ArrowRight' });

    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();
    expect(screen.getByText('operation: 10-19')).toBeInTheDocument();
});

it('keeps the linked range object when a drag step maps to the same linked values', async () => {
    // Perf ids 2 and 3 have no op, and are nearest perf id 1, which belongs to op 10
    const mapping = buildMapping([10, 13, 14, 15, 16, 17, 18, 19]);

    mockLinkedReports(mapping);

    renderRange();
    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();

    const operationRangeBeforeDrag = probedRanges.operation;

    fireEvent.keyDown(getPerformanceMinHandle(), { key: 'ArrowRight' });
    expect(await screen.findByText('performance: 2-10')).toBeInTheDocument();

    expect(screen.getByText('operation: 10-19')).toBeInTheDocument();
    expect(probedRanges.operation).toBe(operationRangeBeforeDrag);
});

it('leaves the operation range alone for a performance value typed while the view report reloads', async () => {
    mockLinkedReports();

    const { reload } = renderRange();

    expect(await screen.findByText('operation: 10-19')).toBeInTheDocument();

    // A view filter change refetches the view report, which has no range until it lands
    reload('performanceRange');

    enterValue(screen.getByLabelText('Performance min value'), '5');
    expect(await screen.findByText('performance: 5-10')).toBeInTheDocument();

    reload('performanceRange', [1, 10]);

    expect(await screen.findByText('performance: 1-10')).toBeInTheDocument();
    expect(screen.getByText('operation: 10-19')).toBeInTheDocument();
});

it('takes the reloaded report’s range after both performance values are cleared mid-reload', async () => {
    mockLinkedReports();

    const { reload } = renderRange();

    enterValue(await screen.findByLabelText('Performance min value'), '5');

    // Perf id 5 belongs to op 14
    expect(await screen.findByText('performance: 5-10')).toBeInTheDocument();
    expect(await screen.findByText('operation: 14-19')).toBeInTheDocument();

    reload('performanceRange');

    enterValue(screen.getByLabelText('Performance min value'), '');
    enterValue(screen.getByLabelText('Performance max value'), '');

    expect(screen.getByText('performance: 5-10')).toBeInTheDocument();
    expect(screen.getByText('operation: 14-19')).toBeInTheDocument();

    // The view report lands with a new range, so Range resets the selection to it
    reload('performanceRange', [2, 8]);

    expect(await screen.findByText('performance: 2-8')).toBeInTheDocument();
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-valuenow', '2');
    expect(screen.getByText('operation: 14-19')).toBeInTheDocument();
});

const TRACKS = [
    ['performance', 'Performance', ROUTES.PERFORMANCE],
    ['operation', 'Operation', ROUTES.OPERATIONS],
] as const;

it('disables the operation inputs on the performance route', async () => {
    mocks.operationRange = [10, 19];

    renderRange(ROUTES.PERFORMANCE);

    expect(await screen.findByLabelText('Operation min value')).toBeDisabled();
    expect(screen.getByLabelText('Operation max value')).toBeDisabled();
});

it('disables the performance inputs, slider and reset during a comparison', async () => {
    renderRange(ROUTES.PERFORMANCE);

    await screen.findByLabelText('Performance min value');
    fireEvent.click(screen.getByRole('button', { name: 'Start comparison' }));

    getPerformanceControls().forEach((control) => expect(control).toBeDisabled());
    // A Blueprint handle is a span, which marks itself disabled with aria-disabled
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-disabled', 'true');
});

it('enables the performance controls again when the comparison ends', async () => {
    renderRange(ROUTES.PERFORMANCE);

    await screen.findByLabelText('Performance min value');
    fireEvent.click(screen.getByRole('button', { name: 'Start comparison' }));
    fireEvent.click(screen.getByRole('button', { name: 'End comparison' }));

    getPerformanceControls().forEach((control) => expect(control).toBeEnabled());
    expect(getPerformanceMinHandle()).toHaveAttribute('aria-disabled', 'false');

    enterValue(screen.getByLabelText('Performance min value'), '3');

    expect(await screen.findByText('performance: 3-10')).toBeInTheDocument();
});

it('drops the draft when a comparison disables a focused performance input', async () => {
    renderRange(ROUTES.PERFORMANCE);

    const input = await screen.findByLabelText('Performance min value');

    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: '5' } });
    expect(input).toHaveValue('5');

    fireEvent.click(screen.getByRole('button', { name: 'Start comparison' }));

    expect(input).toBeDisabled();
    expect(input).toHaveValue('1');
    expect(screen.getByText('performance: 1-10')).toBeInTheDocument();
});

it.each(TRACKS)('draws the %s slider on a track that starts at 0', async (track, label, route) => {
    mocks[`${track}Range` as const] = [0, 10];
    renderRange(route);

    expect(await screen.findByRole('slider', { name: `${label} min range handle` })).toHaveAttribute(
        'aria-valuenow',
        '0',
    );
});

// Only the track under test is loaded, so any slider drawn is that track's
describe.each(TRACKS)('the %s track holding one id', (track, label, route) => {
    const range = `${track}Range` as const;
    // Matched with a plain space: Testing Library normalises the label's non-breaking one
    const namedLabel = { performance: '5 Op5', operation: '5 ttnn.add' }[track];

    beforeEach(() => {
        mocks.performanceRange = null;
        mocks.operations = [{ id: 5, name: 'ttnn.add' }];
    });

    it('shows the id and name in place of the slider, and keeps the inputs', async () => {
        mocks[range] = [5, 5];
        renderRange(route);

        // The title holds the whole name where a narrow footer cuts it short
        expect(await screen.findByText(namedLabel)).toHaveAttribute('title', namedLabel.replace(' ', '\xA0'));
        expect(screen.queryByRole('slider')).not.toBeInTheDocument();
        expect(screen.getByLabelText(`${label} min value`)).toHaveValue('5');
        expect(screen.getByLabelText(`${label} max value`)).toHaveValue('5');
    });

    it('shows the bare id when it has no name, on a track of id 0', async () => {
        mocks[range] = [0, 0];
        renderRange(route);

        expect(await screen.findByText('0')).toBeInTheDocument();
        expect(screen.queryByRole('slider')).not.toBeInTheDocument();
    });

    it('draws the slider on a track of two ids', async () => {
        mocks[range] = [0, 1];
        renderRange(route);

        expect(await screen.findAllByRole('slider')).toHaveLength(2);
    });

    it('swaps between the label and the slider as the track reloads', async () => {
        mocks[range] = [5, 5];
        const { reload } = renderRange(route);

        expect(await screen.findByText(namedLabel)).toBeInTheDocument();

        reload(range, [1, 10]);
        expect(await screen.findAllByRole('slider')).toHaveLength(2);
        expect(screen.queryByText(namedLabel)).not.toBeInTheDocument();

        reload(range, [5, 5]);
        expect(await screen.findByText(namedLabel)).toBeInTheDocument();
        expect(screen.queryByRole('slider')).not.toBeInTheDocument();
    });
});

// An input holds what is typed as a draft and commits it on blur or Enter
describe.each(TRACKS)('the %s inputs', (track, label, route) => {
    const range = `${track}Range` as const;

    const getInput = (input: string) => screen.getByLabelText(`${label} ${input} value`);
    // Each waits for the footer to render the input first. typeInto only drafts; enterInto also presses Enter
    const typeInto = async (input: string, value: string) =>
        fireEvent.change(await screen.findByLabelText(`${label} ${input} value`), { target: { value } });
    const enterInto = async (input: string, value: string) =>
        enterValue(await screen.findByLabelText(`${label} ${input} value`), value);
    // Commits because the input never really had focus: one that had would read the blur as the window losing it
    const blurInto = async (input: string, value: string) => {
        await typeInto(input, value);
        fireEvent.blur(getInput(input));
    };
    const expectSelection = async (selection: string) =>
        expect(await screen.findByText(`${track}: ${selection}`)).toBeInTheDocument();
    const getInputGroup = (input: string) => getInput(input).closest(`.${Classes.INPUT_GROUP}`);
    // A noted input carries the warning intent and a tooltip, and describes itself with a status region holding
    // the same note, so the note is announced when it appears
    const expectNoted = async (input: string, note: string) => {
        await waitFor(() => expect(document.querySelector(`.${Classes.TOOLTIP}`)).toHaveTextContent(note));
        expect(getInputGroup(input)).toHaveClass(Classes.INTENT_WARNING);
        expect(getInput(input)).toHaveAccessibleDescription(note);
        expect(document.getElementById(getInput(input).getAttribute('aria-describedby')!)).toHaveAttribute(
            'role',
            'status',
        );
    };
    // The tooltip may still be closing when the note has gone
    const expectNotNoted = async (input: string) => {
        expect(getInputGroup(input)).not.toHaveClass(Classes.INTENT_WARNING);
        expect(getInput(input)).toHaveAccessibleDescription('');
        await waitFor(() => expect(document.querySelector(`.${Classes.TOOLTIP}`)).not.toBeInTheDocument());
    };

    beforeEach(() => {
        mocks[range] = [1, 10];
    });

    it.each([
        ['min', 'cleared', '', '5-10'],
        ['max', 'cleared', '', '1-5'],
        ['min', 'not a number', 'x', '5-10'],
        ['max', 'not a number', 'x', '1-5'],
    ])('keep the %s value when it is %s while the report reloads', async (input, _change, typed, typedRange) => {
        const { reload } = renderRange(route);

        await enterInto(input, '5');
        await expectSelection(typedRange);

        reload(range);

        await blurInto(input, typed);

        expect(getInput(input)).toHaveValue('5');
        expect(screen.getByText(`${track}: ${typedRange}`)).toBeInTheDocument();
    });

    it.each([
        ['min', '5-10', '7', '7-10', '0-10'],
        ['max', '1-5', '3', '1-3', '0-0'],
    ])(
        'commit a %s value typed while the report reloads, pushing only the other handle',
        async (input, typedRange, typed, committedRange, zeroRange) => {
            const { reload } = renderRange(route);

            await enterInto(input, '5');
            await expectSelection(typedRange);

            reload(range);

            await enterInto(input, typed);
            await expectSelection(committedRange);

            await enterInto(input, '0');
            await expectSelection(zeroRange);
        },
    );

    it('commit a negative min typed while the report reloads, until the new track resets it', async () => {
        const { reload } = renderRange(route);

        await enterInto('min', '5');
        await expectSelection('5-10');

        reload(range);

        await enterInto('min', '-5');
        await expectSelection('-5-10');

        reload(range, [1, 10]);

        await expectSelection('1-10');
    });

    it.each([
        ['min', 'high to be finite', TOO_LONG, '5-10'],
        ['min', 'low to be finite', `-${TOO_LONG}`, '5-10'],
        ['max', 'high to be finite', TOO_LONG, '1-5'],
        ['max', 'low to be finite', `-${TOO_LONG}`, '1-5'],
        ['min', 'high to be exact', UNSAFE, '5-10'],
        ['min', 'low to be exact', `-${UNSAFE}`, '5-10'],
        ['max', 'high to be exact', UNSAFE, '1-5'],
        ['max', 'low to be exact', `-${UNSAFE}`, '1-5'],
    ])(
        'keep the %s value when one too %s is entered while the report reloads',
        async (input, _limit, typed, typedRange) => {
            const { reload } = renderRange(route);

            await enterInto(input, '5');
            await expectSelection(typedRange);

            reload(range);
            await enterInto(input, typed);

            await expectNoted(input, getKeptNote(5));
            expect(screen.getByText(`${track}: ${typedRange}`)).toBeInTheDocument();
            expect(getInput(input)).toHaveValue('5');
        },
    );

    it('commit the largest exact value entered while the report reloads', async () => {
        const { reload } = renderRange(route);

        await expectSelection('1-10');
        reload(range);
        await enterInto('max', String(Number.MAX_SAFE_INTEGER));

        await expectSelection(`1-${Number.MAX_SAFE_INTEGER}`);
        await expectNotNoted('max');
    });

    it.each([
        ['min', 'high', TOO_LONG, '5-10', '10-10', 10],
        ['min', 'low', `-${TOO_LONG}`, '5-10', '1-10', 1],
        ['max', 'high', TOO_LONG, '1-5', '1-10', 10],
        ['max', 'low', `-${TOO_LONG}`, '1-5', '1-1', 1],
    ])(
        'clamp a %s value too %s to be finite to the loaded track',
        async (input, _end, typed, typedRange, clampedRange, end) => {
            renderRange(route);

            await enterInto(input, '5');
            await expectSelection(typedRange);
            await enterInto(input, typed);

            await expectSelection(clampedRange);
            await expectNoted(input, getClampedNote(end));
        },
    );

    it.each([
        ['min', '5-10', '1'],
        ['max', '1-5', '10'],
    ])('send a cleared %s value to its end of the track', async (input, typedRange, trackEnd) => {
        renderRange(route);

        await enterInto(input, '5');
        await expectSelection(typedRange);

        await blurInto(input, '');

        await expectSelection('1-10');
        expect(getInput(input)).toHaveValue(trackEnd);
    });

    it.each([
        ['min', '-5', '5-10', '1-10', '1'],
        ['min', '0', '5-10', '1-10', '1'],
        ['min', '99', '5-10', '10-10', '10'],
        ['max', '99', '1-5', '1-10', '10'],
        ['max', '0', '1-5', '1-1', '1'],
        ['max', '-5', '1-5', '1-1', '1'],
    ])('keep a %s value of %s inside the track', async (input, typed, typedRange, clampedRange, shownValue) => {
        renderRange(route);

        await enterInto(input, '5');
        await expectSelection(typedRange);

        await blurInto(input, typed);

        await expectSelection(clampedRange);
        expect(getInput(input)).toHaveValue(shownValue);
    });

    it.each([
        ['min', '8', 'max', '1-5', '8-8'],
        ['max', '2', 'min', '5-10', '2-2'],
    ])(
        'push the other handle when a %s value of %s passes the %s',
        async (input, typed, otherInput, otherRange, pushedRange) => {
            renderRange(route);

            await enterInto(otherInput, '5');
            await expectSelection(otherRange);

            await blurInto(input, typed);

            await expectSelection(pushedRange);
            expect(getInput(input)).toHaveValue(typed);
            expect(getInput(otherInput)).toHaveValue(typed);
        },
    );

    // From 1-4, a window of 6-8 lies wholly past the max. Typing the max first is the control: it never needed a push
    it.each([
        ['min', '6', '6-6', 'max', '8'],
        ['max', '8', '1-8', 'min', '6'],
    ])(
        'commit the same window when the %s is typed first',
        async (firstInput, firstTyped, firstRange, secondInput, secondTyped) => {
            renderRange(route);

            await enterInto('max', '4');
            await expectSelection('1-4');

            await enterInto(firstInput, firstTyped);
            await expectSelection(firstRange);

            await enterInto(secondInput, secondTyped);
            await expectSelection('6-8');
        },
    );

    it('commit a draft on blur and on Enter', async () => {
        renderRange(route);

        await typeInto('min', '5');
        expect(screen.getByText(`${track}: 1-10`)).toBeInTheDocument();

        fireEvent.blur(getInput('min'));
        await expectSelection('5-10');

        getInput('max').focus();
        await typeInto('max', '7');
        expect(screen.getByText(`${track}: 5-10`)).toBeInTheDocument();

        fireEvent.keyDown(getInput('max'), { key: 'Enter' });
        await expectSelection('5-7');
        expect(getInput('max')).toHaveFocus();
    });

    it('commit only on Enter, not on other keys', async () => {
        mocks[range] = [10, 19];
        renderRange(route);

        await typeInto('min', '15');
        fireEvent.keyDown(getInput('min'), { key: '5' });
        fireEvent.keyDown(getInput('min'), { key: 'Tab' });

        expect(screen.getByText(`${track}: 10-19`)).toBeInTheDocument();
        expect(getInput('min')).toHaveValue('15');

        fireEvent.keyDown(getInput('min'), { key: 'Enter' });

        await expectSelection('15-19');
    });

    it('keep the draft when the window loses focus, and commit it on the real blur', async () => {
        mocks[range] = [10, 19];
        renderRange(route);

        const input = await screen.findByLabelText(`${label} min value`);

        input.focus();
        await typeInto('min', '15');

        // The window losing focus blurs the input but leaves it the active element
        fireEvent.blur(input);

        expect(input).toHaveValue('15');
        expect(screen.getByText(`${track}: 10-19`)).toBeInTheDocument();

        input.blur();

        await expectSelection('15-19');
    });

    it('commit the draft when focus moves to the other input', async () => {
        mocks[range] = [10, 19];
        renderRange(route);

        (await screen.findByLabelText(`${label} min value`)).focus();
        await typeInto('min', '15');

        getInput('max').focus();

        await expectSelection('15-19');
        expect(getInput('min')).toHaveValue('15');
        expect(getInput('max')).toHaveFocus();
    });

    it('push the max when a min typed while the report reloads passes it', async () => {
        const { reload } = renderRange(route);

        await enterInto('max', '5');
        await expectSelection('1-5');

        reload(range);

        await enterInto('min', '20');

        await expectSelection('20-20');
        expect(getInput('min')).toHaveValue('20');
        expect(getInput('max')).toHaveValue('20');
    });

    it('drop a draft whose track reloads, even when the same track comes back', async () => {
        const { reload } = renderRange(route);
        const trackBeforeReload = mocks[range];

        fireEvent.focus(await screen.findByLabelText(`${label} min value`));
        await typeInto('min', '5');

        // As when the query cache serves the earlier key's data again
        reload(range);
        reload(range, trackBeforeReload);
        await expectSelection('1-10');

        fireEvent.blur(getInput('min'));

        expect(screen.getByText(`${track}: 1-10`)).toBeInTheDocument();
        expect(getInput('min')).toHaveValue('1');
    });

    it('show the committed value after Enter', async () => {
        renderRange(route);

        await enterInto('min', '-5');

        expect(getInput('min')).toHaveValue('1');
        expect(screen.getByText(`${track}: 1-10`)).toBeInTheDocument();
    });

    it('drop a draft typed against a track that reloads before it commits', async () => {
        const { reload } = renderRange(route);

        fireEvent.focus(await screen.findByLabelText(`${label} min value`));
        await typeInto('min', '25');

        reload(range, [20, 29]);
        await expectSelection('20-29');

        fireEvent.blur(getInput('min'));

        expect(screen.getByText(`${track}: 20-29`)).toBeInTheDocument();
        expect(getInput('min')).toHaveValue('20');
    });

    it.each([
        ['min', 'x', '5-10'],
        ['max', 'x', '1-5'],
        ['min', '+7', '5-10'],
        ['max', '+7', '1-5'],
        ['min', '7abc', '5-10'],
        ['max', '7abc', '1-5'],
        ['min', '1.5', '5-10'],
        ['max', '1.5', '1-5'],
        ['min', '1e1', '5-10'],
        ['max', '1e1', '1-5'],
    ])('keep the %s value when %s is typed', async (input, typed, typedRange) => {
        renderRange(route);

        await enterInto(input, '5');
        await expectSelection(typedRange);

        await blurInto(input, typed);

        expect(screen.getByText(`${track}: ${typedRange}`)).toBeInTheDocument();
        expect(getInput(input)).toHaveValue('5');
    });

    it.each([
        ['min', 'cleared', '', '5-10', '0-10'],
        ['min', 'typed as 0', '0', '5-10', '0-10'],
        ['max', 'typed as 0', '0', '0-5', '0-0'],
    ])(
        'send a %s value that is %s to 0 on a track from 0',
        async (input, _change, typed, typedRange, committedRange) => {
            mocks[range] = [0, 10];
            renderRange(route);

            await enterInto(input, '5');
            await expectSelection(typedRange);

            await blurInto(input, typed);

            await expectSelection(committedRange);
            expect(getInput(input)).toHaveValue('0');
        },
    );

    it.each([
        ['min', ' 7 ', '7-10'],
        ['max', ' 7 ', '1-7'],
        ['min', '007', '7-10'],
        ['max', '007', '1-7'],
    ])('read a %s value typed as %j as 7', async (input, typed, typedRange) => {
        renderRange(route);

        await enterInto(input, typed);

        await expectSelection(typedRange);
    });

    it('keep the selection object when a typed value clamps to it', async () => {
        renderRange(route);

        await expectSelection('1-10');
        const selectionBeforeTyping = probedRanges[track];

        await enterInto('min', '-5');

        expect(screen.getByText(`${track}: 1-10`)).toBeInTheDocument();
        expect(probedRanges[track]).toBe(selectionBeforeTyping);
    });

    it('commit nothing while a value is typed', async () => {
        mocks[range] = [10, 19];
        renderRange(route);

        fireEvent.focus(await screen.findByLabelText(`${label} min value`));

        // The 1 of a 15 is below the track, and would commit the track start if it applied
        await typeInto('min', '1');
        expect(getInput('min')).toHaveValue('1');
        await typeInto('min', '15');
        expect(getInput('min')).toHaveValue('15');
        expect(screen.getByText(`${track}: 10-19`)).toBeInTheDocument();

        fireEvent.keyDown(getInput('min'), { key: 'Enter' });

        await expectSelection('15-19');
    });

    it('show the committed value once a focused input loses focus', async () => {
        renderRange(route);

        fireEvent.focus(await screen.findByLabelText(`${label} min value`));
        await typeInto('min', '-5');
        expect(getInput('min')).toHaveValue('-5');

        fireEvent.blur(getInput('min'));

        expect(getInput('min')).toHaveValue('1');
        expect(screen.getByText(`${track}: 1-10`)).toBeInTheDocument();
    });

    it('show the new selection when the track reloads while an input has focus', async () => {
        const { reload } = renderRange(route);

        fireEvent.focus(await screen.findByLabelText(`${label} min value`));
        await typeInto('min', '-5');
        expect(getInput('min')).toHaveValue('-5');

        reload(range, [20, 29]);

        await expectSelection('20-29');
        expect(getInput('min')).toHaveValue('20');
    });

    it('show the reset selection when the track reloads with the same ends while an input has focus', async () => {
        const { reload } = renderRange(route);

        fireEvent.focus(await screen.findByLabelText(`${label} min value`));
        await enterInto('min', '5');
        await expectSelection('5-10');
        expect(getInput('min')).toHaveValue('5');

        reload(range, [1, 10]);

        await expectSelection('1-10');
        expect(getInput('min')).toHaveValue('1');
    });

    it('drop the draft after the route disables an input that has focus', async () => {
        renderRange(route);

        fireEvent.focus(await screen.findByLabelText(`${label} min value`));
        await typeInto('min', '5');
        expect(getInput('min')).toHaveValue('5');

        // No blur, as when the browser's Back changes the route
        fireEvent.click(screen.getByRole('button', { name: 'Open operation details' }));
        expect(getInput('min')).toBeDisabled();

        fireEvent.click(screen.getByRole('button', { name: 'Go back' }));

        expect(getInput('min')).toBeEnabled();
        expect(getInput('min')).toHaveValue('1');
        expect(screen.getByText(`${track}: 1-10`)).toBeInTheDocument();
    });

    it('show the text typed after the route enables an input that kept focus', async () => {
        mocks[range] = [10, 19];
        renderRange(route);

        const input = await screen.findByLabelText(`${label} min value`);

        input.focus();
        await enterInto('min', '12');
        await expectSelection('12-19');

        // A browser that leaves focus on a disabled input fires no focus event when the route enables it again
        fireEvent.click(screen.getByRole('button', { name: 'Open operation details' }));
        fireEvent.click(screen.getByRole('button', { name: 'Go back' }));
        expect(input).toHaveFocus();

        await typeInto('min', '1');

        expect(input).toHaveValue('1');
        expect(screen.getByText(`${track}: 12-19`)).toBeInTheDocument();
    });
    it.each([
        ['min', '-5', 1],
        ['max', '99', 10],
    ])('note a %s value entered as %j that the track clamps', async (input, typed, end) => {
        renderRange(route);

        await enterInto(input, typed);

        await expectSelection('1-10');
        await expectNoted(input, getClampedNote(end));
    });

    // The handle starts away from the end it is clamped to, so the commit moves it
    it.each([
        ['min', '-5', '5-10', 1],
        ['max', '99', '1-5', 10],
    ])('note a %s value entered as %j that the track clamps from inside it', async (input, typed, typedRange, end) => {
        renderRange(route);

        await enterInto(input, '5');
        await expectSelection(typedRange);
        await enterInto(input, typed);

        await expectSelection('1-10');
        await expectNoted(input, getClampedNote(end));
    });

    it.each(['min', 'max'])('describe the %s input with an empty status region before any note', async (input) => {
        renderRange(route);

        const field = await screen.findByLabelText(`${label} ${input} value`);
        const status = document.getElementById(field.getAttribute('aria-describedby')!);

        expect(status).toHaveAttribute('role', 'status');
        expect(status).toBeEmptyDOMElement();
    });

    it.each([
        ['min', 'abc', '5-10'],
        ['min', '1.5', '5-10'],
        ['max', 'abc', '1-5'],
    ])('note a %s value entered as %j that is not a whole number', async (input, typed, typedRange) => {
        renderRange(route);

        await enterInto(input, '5');
        await expectSelection(typedRange);
        await enterInto(input, typed);

        expect(getInput(input)).toHaveValue('5');
        await expectNoted(input, getNotWholeNumberNote(5));
    });

    it('note a value cleared while the report reloads: it has no track end to stand for', async () => {
        const { reload } = renderRange(route);

        await enterInto('min', '5');
        await expectSelection('5-10');

        reload(range);
        await enterInto('min', '');

        await expectSelection('5-10');
        await expectNoted('min', getKeptNote(5));
    });

    it.each(['007', ' 7 '])('note nothing for a value entered as %j: it is the committed 7', async (typed) => {
        renderRange(route);

        await enterInto('min', typed);

        await expectSelection('7-10');
        await expectNotNoted('min');
    });

    it.each([
        ['min', '5-10'],
        ['max', '1-5'],
    ])('note nothing for a cleared %s value: it stands for its end of the track', async (input, typedRange) => {
        renderRange(route);

        await enterInto(input, '5');
        await expectSelection(typedRange);
        await enterInto(input, '');

        await expectSelection('1-10');
        await expectNotNoted(input);
    });

    it('note nothing for a value that pushes the other handle: it applies as entered', async () => {
        renderRange(route);

        await enterInto('max', '5');
        // Moving to the min input blurs the max, which clears its note
        fireEvent.blur(getInput('max'));
        await enterInto('min', '8');

        await expectSelection('8-8');
        await expectNotNoted('min');
    });

    it('note nothing for a value committed on blur', async () => {
        renderRange(route);

        await blurInto('min', '-5');

        await expectSelection('1-10');
        await expectNotNoted('min');
    });

    it('clear the note on the next keystroke', async () => {
        renderRange(route);

        await enterInto('min', '-5');
        await expectNoted('min', getClampedNote(1));

        await typeInto('min', '3');

        await expectNotNoted('min');
    });

    // A focused input reads a blur event as the window losing focus while it still holds it
    it('keep the note while the window loses focus, then clear it when the input does', async () => {
        renderRange(route);

        const input = await screen.findByLabelText(`${label} min value`);

        input.focus();
        await enterInto('min', '-5');
        await expectNoted('min', getClampedNote(1));

        fireEvent.blur(input);
        await expectNoted('min', getClampedNote(1));

        // The real blur's render is not flushed before blur() returns
        input.blur();
        await waitFor(() => expect(getInputGroup('min')).not.toHaveClass(Classes.INTENT_WARNING));
        await expectNotNoted('min');
    });

    it('clear the note when a drag moves the value on', async () => {
        renderRange(route);

        await enterInto('min', '-5');
        await expectNoted('min', getClampedNote(1));

        const handle = screen.getByRole('slider', { name: `${label} min range handle` });

        fireEvent.keyDown(handle, { key: 'ArrowRight' });
        fireEvent.keyUp(handle, { key: 'ArrowRight' });

        await expectSelection('2-10');
        await expectNotNoted('min');
    });

    it('clear the note on blur', async () => {
        renderRange(route);

        await enterInto('min', '-5');
        await expectNoted('min', getClampedNote(1));

        fireEvent.blur(getInput('min'));

        await expectNotNoted('min');
    });

    it('keep the note on a second Enter with nothing typed', async () => {
        renderRange(route);

        await enterInto('min', '-5');
        await expectNoted('min', getClampedNote(1));

        fireEvent.keyDown(getInput('min'), { key: 'Enter' });

        await expectNoted('min', getClampedNote(1));
    });

    it('clear the note when the track reloads', async () => {
        const { reload } = renderRange(route);

        await enterInto('min', '-5');
        await expectNoted('min', getClampedNote(1));

        reload(range, [20, 29]);

        await expectSelection('20-29');
        await expectNotNoted('min');
    });

    it('clear the note when the route disables the input', async () => {
        renderRange(route);

        await enterInto('min', '-5');
        await expectNoted('min', getClampedNote(1));

        fireEvent.click(screen.getByRole('button', { name: 'Open operation details' }));
        expect(getInput('min')).toBeDisabled();
        fireEvent.click(screen.getByRole('button', { name: 'Go back' }));

        expect(getInput('min')).toBeEnabled();
        await expectNotNoted('min');
    });
});
