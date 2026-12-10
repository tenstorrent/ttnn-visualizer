// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import MemoryConfigRow from '../src/components/MemoryConfigRow';

afterEach(() => {
    cleanup();
});

const renderRow = (header: string, value: Parameters<typeof MemoryConfigRow>[0]['value']) =>
    render(
        <table>
            <tbody>
                <MemoryConfigRow
                    header={header}
                    value={value}
                />
            </tbody>
        </table>,
    );

describe('MemoryConfigRow', () => {
    it('renders a null value, as the backend sends for a config with no memory layout, as an empty cell', () => {
        const { container } = renderRow('memory_layout', null);

        expect(screen.getByText('MemoryLayout')).toBeInTheDocument();
        expect(container.querySelector('td')).toBeEmptyDOMElement();
    });

    it('renders a shard spec as a nested table', () => {
        const { container } = renderRow('shard_spec', { grid: '(0,0) – (3,0)', shape: [32, 32] });

        expect(container.querySelectorAll('table table')).toHaveLength(1);
        expect(screen.getByText('(0,0) – (3,0)')).toBeInTheDocument();
    });
});
