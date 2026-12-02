// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Classes } from '@blueprintjs/core';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TEST_IDS } from '../src/definitions/TestIds';
import { CHUNK_RELOAD_AT_KEY } from '../src/libs/lazyWithReload';
import { deviceOperation, operationDetailsApi } from './helpers/operationDetailsPageMocks';
import { renderOperationDetailsPage } from './helpers/renderOperationDetailsPage';

// A file of its own: the dialog's chunk fails here, where the sibling spec needs it to load.
const graphChunk = vi.hoisted(() => ({ requested: false }));

vi.mock('../src/hooks/useAPI', async () => (await import('./helpers/operationDetailsPageMocks')).useAPIMock);

// The dialog's chunk is gone, as it is in a tab left open across a deploy.
vi.mock('../src/components/operation-details/DeviceOperationsGraphComponent', () => {
    graphChunk.requested = true;
    throw new TypeError('Failed to fetch dynamically imported module');
});

vi.mock('../src/components/operation-details/L1Plots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DRAMPlots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/MemoryPlotRenderer', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/StackTrace', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DeviceOperationsFullRender', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/TensorDetailsList', () => ({ default: () => null }));
vi.mock('../src/components/OperationArguments', () => ({ default: () => null }));
vi.mock('../src/components/OperationDetailsNavigation', () => ({ default: () => null }));

beforeEach(() => {
    sessionStorage.clear();
    operationDetailsApi.deviceOperations = [deviceOperation];
});

afterEach(() => {
    cleanup();
    operationDetailsApi.deviceOperations = [];
});

describe('OperationDetailsComponent device operations graph chunk failure', () => {
    it('warms the chunk on keyboard focus, and a failed warm-up does not reload the tab', async () => {
        renderOperationDetailsPage();

        fireEvent.focus(screen.getByRole('button', { name: /device operations graph view/i }));
        await waitFor(() => expect(graphChunk.requested).toBe(true));

        expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).toBeNull();
    });

    it('reloads the tab when opening the graph finds its chunk gone, keeping the page up meanwhile', async () => {
        renderOperationDetailsPage();
        const button = screen.getByRole('button', { name: /device operations graph view/i });

        fireEvent.click(button);

        await waitFor(() => expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).not.toBeNull());
        expect(button).toHaveClass(Classes.LOADING);
        expect(screen.getByRole('heading', { name: 'Device operations' })).toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).toBeNull();
    });
});
