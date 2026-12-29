// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router';

import OperationDetails from '../src/routes/OperationDetails';

// The page itself has its own specs; this one is about what the route hands it.
const { mockUseOperationDetails, componentOperationIds, helmetTitles } = vi.hoisted(() => ({
    mockUseOperationDetails: vi.fn(),
    componentOperationIds: [] as number[],
    helmetTitles: [] as string[],
}));

vi.mock('react-helmet-async', () => ({
    Helmet: ({ title }: { title: string }) => {
        helmetTitles.push(title);
        return null;
    },
}));
vi.mock('../src/hooks/useAPI', () => ({
    useOperationDetails: (operationId: number | null) => mockUseOperationDetails(operationId),
}));
vi.mock('../src/components/operation-details/OperationDetailsComponent', () => ({
    default: ({ operationId }: { operationId: number }) => {
        componentOperationIds.push(operationId);
        return null;
    },
}));

const respondWith = (status: 'pending' | 'success' | 'error', name = 'ttnn.matmul') =>
    mockUseOperationDetails.mockImplementation((operationId: number | null) => ({
        operation: null,
        operationDetails: {
            data: status === 'success' ? { id: operationId, name } : undefined,
            status,
        },
    }));

const renderRoute = (path: string) =>
    render(
        <MemoryRouter initialEntries={[path]}>
            <Routes>
                <Route
                    path='/operations/:operationId'
                    element={<OperationDetails />}
                />
            </Routes>
        </MemoryRouter>,
    );

const lastTitle = () => helmetTitles[helmetTitles.length - 1];

beforeEach(() => {
    respondWith('success');
});

afterEach(() => {
    cleanup();
    mockUseOperationDetails.mockReset();
    componentOperationIds.length = 0;
    helmetTitles.length = 0;
});

describe('OperationDetails route id', () => {
    it('opens the operation a numeric segment names', () => {
        renderRoute('/operations/5');

        expect(mockUseOperationDetails).toHaveBeenCalledWith(5);
        expect(componentOperationIds.at(-1)).toBe(5);
        expect(lastTitle()).toBe('5 ttnn.matmul');
    });

    it('opens operation 0', () => {
        renderRoute('/operations/0');

        expect(mockUseOperationDetails).toHaveBeenCalledWith(0);
        expect(componentOperationIds.at(-1)).toBe(0);
    });

    it.each(['5abc', 'abc', '1.5', '-3', '1e5', '99999999999999999999'])(
        'answers %s as not found without querying the operation',
        (segment) => {
            // `5abc` used to open operation 5, and `abc` keyed the detail query on `NaN`,
            // which hashes as `null` and so read the shared "no operation" entry as a success.
            renderRoute(`/operations/${segment}`);

            expect(mockUseOperationDetails).not.toHaveBeenCalled();
            expect(componentOperationIds).toHaveLength(0);
            expect(screen.getByRole('heading', { name: `Operation ${segment} not found` })).toBeInTheDocument();
            expect(lastTitle()).toBe(`Not found Operation ${segment}`);
            expect(screen.getByRole('link', { name: 'View operations list' })).toHaveAttribute('href', '/operations');
        },
    );
});

describe('OperationDetails route title', () => {
    it('titles an operation the report does not have as not found', () => {
        respondWith('error');
        renderRoute('/operations/42');

        expect(lastTitle()).toBe('Not found Operation 42');
    });

    it('sets no title while the operation loads', () => {
        respondWith('pending');
        renderRoute('/operations/42');

        expect(helmetTitles).toHaveLength(0);
    });
});
