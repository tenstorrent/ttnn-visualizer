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
import RouteLoadingFallback from '../src/components/RouteLoadingFallback';

vi.mock('react-helmet-async', () => ({ Helmet: () => null }));

afterEach(cleanup);

describe('lazy routes', () => {
    it('shows the fallback, then the page, through the useRoutes outlet Layout renders', async () => {
        // Pages render through ModalAwareOutlet's useRoutes rather than the data router, so a
        // route-level `lazy` would render nothing there; React.lazy has to resolve through it.
        render(
            <MemoryRouter initialEntries={[ROUTES.MCP]}>
                <Suspense fallback={<RouteLoadingFallback />}>
                    <ModalAwareOutlet />
                </Suspense>
            </MemoryRouter>,
        );

        expect(screen.getByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).toBeInTheDocument();

        expect(await screen.findByRole('heading', { level: 1, name: /agent tools/i })).toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).not.toBeInTheDocument();
    });
});
