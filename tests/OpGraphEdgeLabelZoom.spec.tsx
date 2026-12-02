// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/react';

import type { EdgeProps } from '@xyflow/react';
import type { OpGraphFlowEdge } from '../src/components/operation-graph/opGraphTypes';

// The edge reads the live transform out of the React Flow store, so the store is
// what a test has to drive. `useStore` is handed the component's own selector,
// which keeps the threshold under test rather than duplicated here.
const zoom = vi.hoisted(() => ({ current: 1 }));

// A bare path standing in for React Flow's, so a spec can read the class the edge hands it.
vi.mock('@xyflow/react', async () => {
    const { createElement } = await import('react');
    return {
        BaseEdge: ({ className }: { className?: string }) =>
            createElement('path', { className: ['react-flow__edge-path', className].filter(Boolean).join(' ') }),
        useStore: (selector: (state: { transform: [number, number, number] }) => unknown) =>
            selector({ transform: [0, 0, zoom.current] }),
    };
});

// Imported after the `vi.mock` factory so the stub is registered first.
/* eslint-disable import/first */
import OpGraphEdge from '../src/components/operation-graph/OpGraphEdge';
import { EDGE_OVERVIEW_CLASS } from '../src/components/operation-graph/opGraphZoom';
/* eslint-enable import/first */

const EDGE_PROPS = {
    id: '1-2-0',
    source: '1',
    target: '2',
    sourceX: 0,
    sourceY: 0,
    targetX: 100,
    targetY: 200,
    label: '[1, 32, 32]',
    data: { parallelIndex: 0 },
} as unknown as EdgeProps<OpGraphFlowEdge>;

const renderEdgeAtZoom = (value: number) => {
    zoom.current = value;
    return render(
        <svg>
            <OpGraphEdge {...EDGE_PROPS} />
        </svg>,
    ).container;
};

const renderAtZoom = (value: number) => renderEdgeAtZoom(value).querySelectorAll('.op-graph-edge-label');

const edgePathAtZoom = (value: number) => renderEdgeAtZoom(value).querySelector('.react-flow__edge-path') as Element;

afterEach(cleanup);

describe('OpGraphEdge label zoom gate', () => {
    it('draws the label at a zoom where it is still readable', () => {
        expect(renderAtZoom(1)).toHaveLength(1);
    });

    it('drops the label once zoomed past legibility', () => {
        // A whole-graph overview sits well below this; the labels there cost a
        // text layout and repaint per pan frame while rendering under 8px.
        expect(renderAtZoom(0.4)).toHaveLength(0);
    });

    it('keeps the label, and the path out of overview, exactly at the threshold', () => {
        // One threshold for both, so overview is a single step rather than two. #1902
        const atThreshold = renderEdgeAtZoom(0.7);
        expect(atThreshold.querySelectorAll('.op-graph-edge-label')).toHaveLength(1);
        expect(atThreshold.querySelector('.react-flow__edge-path')).not.toHaveClass(EDGE_OVERVIEW_CLASS);
        cleanup();
        const below = renderEdgeAtZoom(0.69);
        expect(below.querySelectorAll('.op-graph-edge-label')).toHaveLength(0);
        expect(below.querySelector('.react-flow__edge-path')).toHaveClass(EDGE_OVERVIEW_CLASS);
    });

    it('has nothing to draw when the edge carries no shape', () => {
        zoom.current = 1;
        const { container } = render(
            <svg>
                <OpGraphEdge
                    {...EDGE_PROPS}
                    label={undefined}
                />
            </svg>,
        );
        expect(container.querySelectorAll('.op-graph-edge-label')).toHaveLength(0);
    });
});

// The stylesheet widens the critical path and drops its arrowhead on this class; off-path edges
// carry it too but match no rule, so they keep thinning with zoom. #1902
describe('OpGraphEdge overview path', () => {
    it('marks the path once zoomed past the labels', () => {
        expect(edgePathAtZoom(0.05)).toHaveClass(EDGE_OVERVIEW_CLASS);
    });

    it('leaves the path as it was at working zoom', () => {
        expect(edgePathAtZoom(1)).not.toHaveClass(EDGE_OVERVIEW_CLASS);
    });
});
