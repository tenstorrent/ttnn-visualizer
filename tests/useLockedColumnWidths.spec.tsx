// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, render } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import useLockedColumnWidths from '../src/hooks/useLockedColumnWidths';

type Layout = Partial<Record<'offsetWidth' | 'scrollWidth' | 'clientWidth', number>>;

// jsdom lays nothing out, so each test says what layout the hook reads.
const setLayout = (element: Element, layout: Layout) => {
    for (const [property, value] of Object.entries(layout)) {
        Object.defineProperty(element, property, { configurable: true, value });
    }
};

// A ref sets the layout as the element mounts, before the hook's layout effect reads it.
const withLayout = (layout: Layout | undefined) => (element: Element | null) => {
    if (element && layout) {
        setLayout(element, layout);
    }
};

interface NewRow {
    /** Renders one cell spanning both columns rather than a cell per column. */
    isSpanning?: boolean;
    /** The layout of the row's last cell. */
    cellLayout: Layout;
}

interface HarnessProps {
    layoutKey?: string;
    isReady?: boolean;
    tableKey?: string;
    /** Header widths a newly mounted table lays out at. */
    headerWidths?: number[];
    /** Stands for what the rows show: a new value says a retained row may show something else. */
    content?: number;
    newRow?: NewRow;
}

function Harness({
    layoutKey = 'columns',
    isReady = true,
    tableKey = 'table',
    headerWidths,
    newRow,
    content = 0,
}: HarnessProps) {
    const [scrollBox, setScrollBox] = useState<HTMLDivElement | null>(null);

    useLockedColumnWidths({ scrollBox, layoutKey, isReady, contentDeps: [content] });

    return (
        <div ref={setScrollBox}>
            <table key={tableKey}>
                <colgroup>
                    <col />
                    <col />
                </colgroup>
                <thead>
                    <tr>
                        <th ref={withLayout(headerWidths && { offsetWidth: headerWidths[0] })}>a</th>
                        <th ref={withLayout(headerWidths && { offsetWidth: headerWidths[1] })}>b</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <td>1</td>
                        <td>2</td>
                    </tr>
                    {newRow?.isSpanning && (
                        <tr>
                            <td
                                colSpan={2}
                                ref={withLayout(newRow.cellLayout)}
                            >
                                advice
                            </td>
                        </tr>
                    )}
                    {newRow && !newRow.isSpanning && (
                        <tr>
                            <td>3</td>
                            <td ref={withLayout(newRow.cellLayout)}>4</td>
                        </tr>
                    )}
                </tbody>
            </table>
        </div>
    );
}

const setHeaderWidths = (container: HTMLElement, widths: number[]) =>
    container.querySelectorAll('th').forEach((cell, index) => setLayout(cell, { offsetWidth: widths[index] }));

const colWidths = (container: HTMLElement) => Array.from(container.querySelectorAll('col'), (col) => col.style.width);

// Renders unready, then ready once the headers have widths, so the lock takes those widths.
const renderLocked = (headerWidths: number[], boxWidth = 800) => {
    const result = render(<Harness isReady={false} />);
    setHeaderWidths(result.container, headerWidths);
    setLayout(result.container.firstElementChild!, { clientWidth: boxWidth });
    result.rerender(<Harness />);

    return result;
};

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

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
        rerender(<Harness />);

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
        const { container, rerender } = renderLocked([40, 120]);

        // Nothing else changes, as when a sort at the top shows new rows over the same range.

        rerender(<Harness newRow={{ cellLayout: { scrollWidth: 150, clientWidth: 110 } }} />);

        expect(colWidths(container)).toEqual(['40px', '160px']);
        expect(container.querySelector('table')!.style.width).toBe('200px');
    });

    it('does not read again a row it has already checked', () => {
        const { container, rerender } = renderLocked([40, 120]);

        const [, secondCell] = Array.from(container.querySelectorAll('tbody td'));
        setLayout(secondCell, { scrollWidth: 150, clientWidth: 110 });
        rerender(<Harness />);

        expect(colWidths(container)).toEqual(['40px', '120px']);
    });

    it('checks a retained row again when what the rows show changes', () => {
        const { container, rerender } = renderLocked([40, 120]);

        // The same `<tr>` now holds a longer value, as a comparison sub-row does on normalising.
        const [, secondCell] = Array.from(container.querySelectorAll('tbody td'));
        setLayout(secondCell, { scrollWidth: 150, clientWidth: 110 });
        rerender(<Harness content={1} />);

        expect(colWidths(container)).toEqual(['40px', '160px']);
    });

    it('ignores rows that span every column', () => {
        const { container, rerender } = renderLocked([40, 120]);

        rerender(<Harness newRow={{ isSpanning: true, cellLayout: { scrollWidth: 500, clientWidth: 160 } }} />);

        expect(colWidths(container)).toEqual(['40px', '120px']);
    });

    it('measures a table that replaces the locked one', () => {
        const { container, rerender } = renderLocked([40, 120]);

        rerender(
            <Harness
                tableKey='replacement'
                headerWidths={[70, 80]}
            />,
        );

        expect(container.querySelector('table')!.style.tableLayout).toBe('fixed');
        expect(colWidths(container)).toEqual(['70px', '80px']);
    });

    it('lets the table lay itself out again when the columns change before it is ready', () => {
        const { container, rerender } = renderLocked([40, 120]);

        rerender(
            <Harness
                layoutKey='other columns'
                isReady={false}
            />,
        );

        expect(container.querySelector('table')!.style.tableLayout).toBe('');
        expect(colWidths(container)).toEqual(['', '']);
    });

    describe('when the scroll box resizes', () => {
        let reportResize: () => void;
        const disconnect = vi.fn();

        const stubResizeObserver = () => {
            disconnect.mockClear();
            vi.stubGlobal(
                'ResizeObserver',
                class {
                    constructor(callback: () => void) {
                        reportResize = callback;
                    }

                    observe = vi.fn();

                    disconnect = disconnect;
                },
            );
        };

        it('measures again when the box width changes', () => {
            stubResizeObserver();
            const { container } = renderLocked([40, 120], 800);

            setHeaderWidths(container, [30, 90]);
            setLayout(container.firstElementChild!, { clientWidth: 600 });
            reportResize();

            expect(colWidths(container)).toEqual(['30px', '90px']);
        });

        it('holds the widths through a sub-pixel change', () => {
            stubResizeObserver();
            const { container } = renderLocked([40, 120], 800);

            setHeaderWidths(container, [30, 90]);
            setLayout(container.firstElementChild!, { clientWidth: 800.5 });
            reportResize();

            expect(colWidths(container)).toEqual(['40px', '120px']);
        });

        it('stops observing on unmount', () => {
            stubResizeObserver();
            const { unmount } = renderLocked([40, 120]);

            unmount();

            expect(disconnect).toHaveBeenCalled();
        });
    });
});
