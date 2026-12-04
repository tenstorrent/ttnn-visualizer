// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { RefObject, useEffect, useLayoutEffect, useRef } from 'react';

interface ColumnWidthLock {
    key: string;
    /** The element the widths are on: a remounted table, say after a loading skeleton, starts afresh. */
    table: HTMLTableElement;
    widths: number[];
    /** The scroll box's width when the widths were taken. */
    boxWidth: number;
}

interface UseLockedColumnWidthsOptions {
    /** The scroll box holding the table, whose `<colgroup>` has one `<col>` per header cell. */
    scrollRef: RefObject<HTMLDivElement | null>;
    /** Changes when the columns or the report change, which takes new widths. */
    layoutKey: string;
    /** True once the table shows a full window of rows, so the first widths are not the header's alone. */
    isReady: boolean;
    /** Changes whenever different rows render, so newly shown rows are checked for overflow. */
    renderedRowsKey: unknown;
}

const getTable = (scrollBox: HTMLDivElement | null) => scrollBox?.querySelector('table') ?? null;

const applyWidths = (table: HTMLTableElement, widths: number[] | null) => {
    table.style.tableLayout = widths ? 'fixed' : '';
    table.style.width = widths ? `${widths.reduce((total, width) => total + width, 0)}px` : '';
    table.querySelectorAll<HTMLTableColElement>('colgroup col').forEach((col, index) => {
        col.style.width = widths?.[index] !== undefined ? `${widths[index]}px` : '';
    });
};

// Lays the table out on its own, then reads the widths it chose.
const measureWidths = (table: HTMLTableElement) => {
    applyWidths(table, null);

    return Array.from(table.querySelectorAll<HTMLTableCellElement>('thead th'), (cell) => cell.offsetWidth);
};

// The widths a rendered row needs beyond the locked ones, or null when every value fits.
const growToFit = (table: HTMLTableElement, widths: number[]): number[] | null => {
    let grownWidths: number[] | null = null;

    table.querySelectorAll<HTMLTableRowElement>('tbody tr').forEach((row) => {
        // Spacer and advice rows span every column in one cell.
        if (row.cells.length !== widths.length) {
            return;
        }

        Array.from(row.cells).forEach((cell, index) => {
            const overflow = cell.scrollWidth - cell.clientWidth;

            if (overflow > 1) {
                grownWidths ??= [...widths];
                grownWidths[index] = Math.max(grownWidths[index], widths[index] + overflow);
            }
        });
    });

    return grownWidths;
};

// Auto table layout sizes columns from the rows it is given, and a virtualised table is given
// only the rows in view, so its columns would shift while scrolling. This takes the widths of
// the first full window in pixels, since the table is usually wider than its box, and holds
// them until the layout key or the box's width changes. A later row whose value overflows
// widens its column rather than wrapping mid-token: columns only grow, so they shift rarely.
// The widths are layout, not render state, so they go straight onto the table's own styles,
// which React does not manage, and taking or growing them costs no re-render.
const useLockedColumnWidths = ({ scrollRef, layoutKey, isReady, renderedRowsKey }: UseLockedColumnWidthsOptions) => {
    const lockRef = useRef<ColumnWidthLock | null>(null);

    useLayoutEffect(() => {
        const scrollBox = scrollRef.current;
        const table = getTable(scrollBox);

        if (!scrollBox || !table) {
            lockRef.current = null;
            return;
        }

        const lock = lockRef.current;

        if (lock?.key !== layoutKey || lock.table !== table) {
            lockRef.current = null;

            if (!isReady) {
                applyWidths(table, null);
                return;
            }

            const widths = measureWidths(table);
            lockRef.current = { key: layoutKey, table, widths, boxWidth: scrollBox.clientWidth };
            applyWidths(table, widths);
            return;
        }

        const grownWidths = growToFit(table, lock.widths);

        if (grownWidths) {
            lock.widths = grownWidths;
            applyWidths(table, grownWidths);
        }
    }, [scrollRef, layoutKey, isReady, renderedRowsKey]);

    // A resize, such as collapsing the navigation rail, measures again. The observer's first
    // report is the width the lock was taken at.
    useEffect(() => {
        const scrollBox = scrollRef.current;

        if (isReady && scrollBox && 'ResizeObserver' in window) {
            const observer = new ResizeObserver(() => {
                const lock = lockRef.current;

                if (lock && Math.abs(lock.boxWidth - scrollBox.clientWidth) > 1) {
                    lock.widths = measureWidths(lock.table);
                    lock.boxWidth = scrollBox.clientWidth;
                    applyWidths(lock.table, lock.widths);
                }
            });
            observer.observe(scrollBox);

            return () => observer.disconnect();
        }

        return undefined;
    }, [scrollRef, isReady]);
};

export default useLockedColumnWidths;
