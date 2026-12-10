// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useEffect, useLayoutEffect, useRef } from 'react';

interface ColumnWidthLock {
    key: string;
    /** The element the widths are on: a remounted table, say after a loading skeleton, starts afresh. */
    table: HTMLTableElement;
    widths: number[];
    /** The scroll box's width when the widths were taken. */
    boxWidth: number;
    /** Rows already checked against the widths: columns only grow, so they still fit. */
    checkedRows: WeakSet<HTMLTableRowElement>;
    /** What the rows showed when they were checked. */
    contentDeps: readonly unknown[];
}

interface UseLockedColumnWidthsOptions {
    /** The scroll box holding the table, whose `<colgroup>` has one `<col>` per header cell. */
    scrollBox: HTMLDivElement | null;
    /** Changes when the columns or the report change, which takes new widths. */
    layoutKey: string;
    /** True once the table shows a full window of rows, so the first widths are not the header's alone. */
    isReady: boolean;
    /**
     * What the rows show, such as the item list and what formats it. A memoised row keeps its
     * `<tr>` while its key holds, even when its values change, so a change here checks every
     * rendered row again rather than only the newly mounted ones.
     */
    contentDeps: readonly unknown[];
}

// Layout widths round to whole pixels, so a difference this small is rounding, not a change.
const SUBPIXEL_TOLERANCE_PX = 1;

const isSameDeps = (previous: readonly unknown[], next: readonly unknown[]) =>
    previous.length === next.length && previous.every((dep, index) => Object.is(dep, next[index]));

const getTable = (scrollBox: HTMLDivElement | null) => scrollBox?.querySelector('table') ?? null;

const getBodyRows = (table: HTMLTableElement) => table.querySelectorAll<HTMLTableRowElement>('tbody tr');

const applyWidths = (table: HTMLTableElement, widths: number[] | null) => {
    table.style.tableLayout = widths ? 'fixed' : '';
    table.style.width = widths ? `${widths.reduce((total, width) => total + width, 0)}px` : '';
    table.querySelectorAll<HTMLTableColElement>('colgroup col').forEach((col, index) => {
        col.style.width = widths?.[index] !== undefined ? `${widths[index]}px` : '';
    });
};

// Lays the table out on its own, fixes the widths it chose, and counts every rendered row as
// fitting them, since the auto layout sized the columns from those rows.
const takeWidths = (
    key: string,
    contentDeps: readonly unknown[],
    table: HTMLTableElement,
    scrollBox: HTMLDivElement,
): ColumnWidthLock => {
    applyWidths(table, null);

    const widths = Array.from(table.querySelectorAll<HTMLTableCellElement>('thead th'), (cell) => cell.offsetWidth);
    applyWidths(table, widths);

    return {
        key,
        table,
        widths,
        boxWidth: scrollBox.clientWidth,
        checkedRows: new WeakSet(getBodyRows(table)),
        contentDeps,
    };
};

// The widths the newly rendered rows need beyond the locked ones, or null when every value
// fits. Rows rendered before were checked then, so a scroll reads only the rows it mounted.
const growToFit = (lock: ColumnWidthLock): number[] | null => {
    const { table, widths, checkedRows } = lock;
    let grownWidths: number[] | null = null;

    getBodyRows(table).forEach((row) => {
        if (checkedRows.has(row)) {
            return;
        }

        checkedRows.add(row);

        // Spacer and advice rows span every column in one cell.
        if (row.cells.length !== widths.length) {
            return;
        }

        Array.from(row.cells).forEach((cell, index) => {
            const overflow = cell.scrollWidth - cell.clientWidth;

            if (overflow > SUBPIXEL_TOLERANCE_PX) {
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
const useLockedColumnWidths = ({ scrollBox, layoutKey, isReady, contentDeps }: UseLockedColumnWidthsOptions) => {
    const lockRef = useRef<ColumnWidthLock | null>(null);

    // After every render, not on a change of rendered range: a sort at the top shows new rows
    // over the same range. Rows already checked are skipped while the content holds, so a
    // scroll reads only the rows it mounted.
    useLayoutEffect(() => {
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

            lockRef.current = takeWidths(layoutKey, contentDeps, table, scrollBox);
            return;
        }

        if (!isSameDeps(lock.contentDeps, contentDeps)) {
            lock.checkedRows = new WeakSet();
            lock.contentDeps = contentDeps;
        }

        const grownWidths = growToFit(lock);

        if (grownWidths) {
            lock.widths = grownWidths;
            applyWidths(table, grownWidths);
        }
    });

    // A resize, such as collapsing the navigation rail, measures again. The observer's first
    // report is the width the lock was taken at.
    useEffect(() => {
        if (isReady && scrollBox && 'ResizeObserver' in window) {
            const observer = new ResizeObserver(() => {
                const lock = lockRef.current;

                if (lock && Math.abs(lock.boxWidth - scrollBox.clientWidth) > SUBPIXEL_TOLERANCE_PX) {
                    lockRef.current = takeWidths(lock.key, lock.contentDeps, lock.table, scrollBox);
                }
            });
            observer.observe(scrollBox);

            return () => observer.disconnect();
        }

        return undefined;
    }, [scrollBox, isReady]);
};

export default useLockedColumnWidths;
