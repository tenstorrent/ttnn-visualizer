// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Suspense } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import ROUTES from '../src/definitions/Routes';
import { TEST_IDS } from '../src/definitions/TestIds';
import { CHUNK_RELOAD_AT_KEY } from '../src/libs/lazyWithReload';
import { ModalAwareOutlet } from '../src/libs/ModalAwareOutlet';
import FullHeightLoader from '../src/components/FullHeightLoader';

// A file of its own: vi.mock is hoisted file-wide, and routeLazyLoading.spec.tsx needs the MCP page to load.
// The page's chunk is gone, as it is in a tab left open across a deploy.
vi.mock('../src/routes/MCP', () => {
    throw new TypeError('Failed to fetch dynamically imported module');
});

beforeEach(() => sessionStorage.clear());

afterEach(cleanup);

describe('route chunk failure', () => {
    it('reloads the tab through lazyWithReload, keeping the fallback up rather than reaching ErrorPage', async () => {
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

        await waitFor(() => expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).not.toBeNull());
        expect(screen.getByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).toBeInTheDocument();
    });
});
