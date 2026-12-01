// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Suspense } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import ROUTES from '../src/definitions/Routes';
import { TEST_IDS } from '../src/definitions/TestIds';
import { ModalAwareOutlet } from '../src/libs/ModalAwareOutlet';
import FullHeightLoader from '../src/components/FullHeightLoader';

vi.mock('react-helmet-async', () => ({ Helmet: () => null }));

afterEach(cleanup);

describe('lazy routes', () => {
    it('shows the fallback, then the page, through the useRoutes outlet Layout renders', async () => {
        // Pages render through ModalAwareOutlet's useRoutes rather than the data router, so a
        // route-level `lazy` would render nothing there; React.lazy has to resolve through it.
        render(
            <MemoryRouter initialEntries={[ROUTES.MCP]}>
                <Suspense
                    fallback={
                        <FullHeightLoader
                            label='Loading page'
                            testId={TEST_IDS.ROUTE_LOADING_FALLBACK}
                        />
                    }
                >
                    <ModalAwareOutlet />
                </Suspense>
            </MemoryRouter>,
        );

        expect(screen.getByRole('status', { name: 'Loading page' })).toBeInTheDocument();

        expect(await screen.findByRole('heading', { level: 1, name: /agent tools/i })).toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).not.toBeInTheDocument();
    });

    // `lazy` only finds a missing default export when the page first renders, so check them all here.
    // Most are cheap; the Plotly and React Flow pages are why the timeout is long.
    it.each([
        'Operations',
        'OperationDetails',
        'Tensors',
        'BufferSummary',
        'Styleguide',
        'GraphView',
        'Performance',
        'NPE',
        'MLIR',
        'MCP',
    ])(
        'gives the %s page a component as its default export',
        async (page) => {
            const module = (await import(`../src/routes/${page}.tsx`)) as { default: unknown };

            expect(typeof module.default).toBe('function');
        },
        30_000,
    );
});
