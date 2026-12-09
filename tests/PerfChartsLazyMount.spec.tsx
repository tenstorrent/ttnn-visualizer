// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import { IntersectionObserverStub, stubIntersectionObserver } from './helpers/intersectionObserverStub';
import { TestProviders } from './helpers/TestProviders';
import { makeTypedPerfRow } from './helpers/perfRowFixtures';
import PerfCharts from '../src/components/performance/PerfCharts';
import { FILTERABLE_CHART_ENTRIES } from '../src/definitions/PerformanceCharts';
import { MarkerColours } from '../src/definitions/PerfTable';

// The tab-level property the lazy mount is for: with every chart out of range nothing plots, each
// chart is observed on its own, and the jump index still finds every chart by id.

const ROWS = [
    makeTypedPerfRow({ id: 1, raw_op_code: 'Matmul', device_time: 1_000, cores: 16 }),
    makeTypedPerfRow({ id: 2, raw_op_code: 'Conv2d', op_code: 'Conv2d', device_time: 3_000, cores: 32 }),
];
const MARKERS = [
    { opCode: 'Matmul', colour: MarkerColours[0] },
    { opCode: 'Conv2d', colour: MarkerColours[1] },
];

const renderCharts = () =>
    render(
        <TestProviders>
            <PerfCharts
                filteredPerfData={ROWS}
                selectedOpCodes={MARKERS}
            />
        </TestProviders>,
    );

/** The id of the chart frame around the slot an observer watches. */
const chartIdOf = (observer: IntersectionObserverStub) => observer.observed[0].closest('[id]')?.id;

beforeEach(() => {
    stubIntersectionObserver();
});

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
    vi.unstubAllGlobals();
});

describe('PerfCharts with every chart out of range', () => {
    it('plots nothing, observes each chart on its own, and keeps every index entry findable', () => {
        renderCharts();

        expect(getPlotInstances()).toHaveLength(0);
        expect(IntersectionObserverStub.instances.map(chartIdOf)).toEqual(
            FILTERABLE_CHART_ENTRIES.map((entry) => entry.id),
        );

        FILTERABLE_CHART_ENTRIES.forEach((entry) => {
            expect(document.getElementById(entry.id)).toBeInTheDocument();
        });
    });

    it('plots only the chart that nears the viewport', () => {
        renderCharts();
        const observer = IntersectionObserverStub.instances[1];

        act(() => observer.fire(true));

        expect(getPlotInstances()).toHaveLength(1);
        // Each observer watches its chart's plot slot, which holds the Plot once it mounts.
        IntersectionObserverStub.instances.forEach((other) => {
            expect(other.observed[0].childElementCount).toBe(other === observer ? 1 : 0);
        });
    });
});
