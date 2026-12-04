// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, render } from '@testing-library/react';
import { useRef } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import useLockedColumnWidths from '../src/hooks/useLockedColumnWidths';

interface HarnessProps {
    layoutKey?: string;
    isReady?: boolean;
    renderedRowsKey?: number;
    hasSpanningRow?: boolean;
}

function Harness({ layoutKey = 'columns', isReady = true, renderedRowsKey = 0, hasSpanningRow = false }: HarnessProps) {
    const scrollRef = useRef<HTMLDivElement | null>(null);

    useLockedColumnWidths({ scrollRef, layoutKey, isReady, renderedRowsKey });

    return (
        <div ref={scrollRef}>
            <table>
                <colgroup>
                    <col />
                    <col />
                </colgroup>
                <thead>
                    <tr>
                        <th>a</th>
                        <th>b</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td>1</td>
                        <td>2</td>
                    </tr>
                    {hasSpanningRow && (
                        <tr>
                            <td colSpan={2}>advice</td>
                        </tr>
                    )}
                </tbody>
            </table>
        </div>
    );
}

// jsdom lays nothing out, so each test says what layout the hook reads.
const setLayout = (
    element: Element,
    layout: Partial<Record<'offsetWidth' | 'scrollWidth' | 'clientWidth', number>>,
) => {
    for (const [property, value] of Object.entries(layout)) {
        Object.defineProperty(element, property, { configurable: true, value });
    }
};

const setHeaderWidths = (container: HTMLElement, widths: number[]) =>
    container.querySelectorAll('th').forEach((cell, index) => setLayout(cell, { offsetWidth: widths[index] }));

const colWidths = (container: HTMLElement) => Array.from(container.querySelectorAll('col'), (col) => col.style.width);

afterEach(cleanup);

describe('useLockedColumnWidths', () => {
    it('leaves the table to lay itself out until it is ready', () => {
        const { container } = render(<Harness isReady={false} />);

        expect(container.querySelector('table')!.style.tableLayout).toBe('');
        expect(colWidths(container)).toEqual(['', '']);
    });

    it('fixes the widths the table chose once it is ready, and holds them', () => {
        const { container, rerender } = render(<Harness isReady={false} />);
        setHeaderWidths(container, [40, 120]);

        rerender(<Harness />);
        const table = container.querySelector('table')!;

        expect(table.style.tableLayout).toBe('fixed');
        expect(table.style.width).toBe('160px');
        expect(colWidths(container)).toEqual(['40px', '120px']);

        setHeaderWidths(container, [10, 10]);
        rerender(<Harness renderedRowsKey={1} />);

        expect(colWidths(container)).toEqual(['40px', '120px']);
    });

    it('measures again when the columns change', () => {
        const { container, rerender } = render(<Harness isReady={false} />);
        setHeaderWidths(container, [40, 120]);
        rerender(<Harness />);

        setHeaderWidths(container, [60, 90]);
        rerender(<Harness layoutKey='other columns' />);

        expect(colWidths(container)).toEqual(['60px', '90px']);
    });

    it('widens only the column a newly rendered value overflows', () => {
        const { container, rerender } = render(<Harness isReady={false} />);
        setHeaderWidths(container, [40, 120]);
        rerender(<Harness />);

        const [, secondCell] = Array.from(container.querySelectorAll('tbody td'));
        setLayout(secondCell, { scrollWidth: 150, clientWidth: 110 });
        rerender(<Harness renderedRowsKey={1} />);

        expect(colWidths(container)).toEqual(['40px', '160px']);
        expect(container.querySelector('table')!.style.width).toBe('200px');
    });

    it('ignores rows that span every column', () => {
        const { container, rerender } = render(<Harness isReady={false} />);
        setHeaderWidths(container, [40, 120]);
        rerender(<Harness hasSpanningRow />);

        const spanningCell = container.querySelector('td[colspan]')!;
        setLayout(spanningCell, { scrollWidth: 500, clientWidth: 160 });
        rerender(
            <Harness
                hasSpanningRow
                renderedRowsKey={1}
            />,
        );

        expect(colWidths(container)).toEqual(['40px', '120px']);
    });
});
