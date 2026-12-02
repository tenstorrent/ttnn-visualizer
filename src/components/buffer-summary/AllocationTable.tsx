// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import { useAtomValue } from 'jotai';
import { Link } from 'react-router';
import { Cell, Column, ColumnHeaderCell, Table2 } from '@blueprintjs/table';
import { HotkeysProvider } from '@blueprintjs/core';
import '@blueprintjs/table/lib/css/table.css';
import { ALLOCATION_KIND_LABEL, getAllocationKindColours } from '../../definitions/AllocationSizes';
import ROUTES from '../../definitions/Routes';
import { TEST_IDS } from '../../definitions/TestIds';
import { formatMemorySize, toHex } from '../../functions/math';
import { formatOperationIdAndName } from '../../functions/formatting';
import useSortTable from '../../hooks/useSortTable';
import { Allocation } from '../../model/AllocationSizes';
import { showHexAtom } from '../../store/app';
import SortableHeaderLabel from '../performance/SortableHeaderLabel';

enum AllocationColumnKey {
    KIND = 'kind',
    SIZE = 'size',
    ADDRESS = 'address',
    TENSOR_ID = 'tensorId',
    FIRST_OPERATION_ID = 'firstOperationId',
    LAST_OPERATION_ID = 'lastOperationId',
}

interface AllocationColumn {
    key: AllocationColumnKey;
    name: string;
    width: number;
}

const COLUMNS: readonly AllocationColumn[] = [
    { key: AllocationColumnKey.KIND, name: 'Type', width: 150 },
    { key: AllocationColumnKey.SIZE, name: 'Size', width: 130 },
    { key: AllocationColumnKey.ADDRESS, name: 'Address', width: 120 },
    { key: AllocationColumnKey.TENSOR_ID, name: 'Tensor', width: 120 },
    { key: AllocationColumnKey.FIRST_OPERATION_ID, name: 'First operation', width: 300 },
    { key: AllocationColumnKey.LAST_OPERATION_ID, name: 'Last operation', width: 300 },
];

/** `useSortTable` reads fields by name, which an interface does not promise. */
type AllocationRow = Pick<Allocation, keyof Allocation>;

interface AllocationTableProps {
    allocations: readonly Allocation[];
    operationNamesById: ReadonlyMap<number, string>;
}

function AllocationTable({ allocations, operationNamesById }: AllocationTableProps) {
    const showHex = useAtomValue(showHexAtom);
    const colours = useMemo(() => getAllocationKindColours(), []);
    const { sortTableFields, changeSorting, sortingColumn, sortDirection } = useSortTable(
        AllocationColumnKey.FIRST_OPERATION_ID,
    );

    const rows = useMemo(() => sortTableFields<AllocationRow>([...allocations]), [allocations, sortTableFields]);

    const renderCell = (key: AllocationColumnKey) => (rowIndex: number) => {
        const allocation = rows[rowIndex];

        switch (key) {
            case AllocationColumnKey.KIND:
                return (
                    <Cell>
                        <span
                            className='allocation-kind-swatch'
                            style={{ backgroundColor: colours[allocation.kind] }}
                        />
                        {ALLOCATION_KIND_LABEL[allocation.kind]}
                    </Cell>
                );
            case AllocationColumnKey.SIZE:
                return <Cell>{formatMemorySize(allocation.size, 2)}</Cell>;
            case AllocationColumnKey.ADDRESS:
                return <Cell>{showHex ? toHex(allocation.address) : allocation.address}</Cell>;
            case AllocationColumnKey.TENSOR_ID:
                return <Cell>{allocation.tensorId !== null ? `Tensor ${allocation.tensorId}` : ''}</Cell>;
            case AllocationColumnKey.FIRST_OPERATION_ID:
            case AllocationColumnKey.LAST_OPERATION_ID: {
                const operationId = allocation[key];

                return (
                    <Cell interactive>
                        <Link to={`${ROUTES.OPERATIONS}/${operationId}`}>
                            {formatOperationIdAndName(operationId, operationNamesById.get(operationId))}
                        </Link>
                    </Cell>
                );
            }
            default:
                return <Cell />;
        }
    };

    const renderHeader = ({ key, name }: AllocationColumn) => (
        <ColumnHeaderCell
            className='allocation-table-header'
            nameRenderer={() => (
                <SortableHeaderLabel
                    columnKey={key}
                    label={name}
                    sortable
                    sortingColumn={sortingColumn}
                    sortDirection={sortDirection}
                    onSort={changeSorting}
                />
            )}
        />
    );

    return (
        <HotkeysProvider>
            <div
                className='allocation-table'
                data-testid={TEST_IDS.ALLOCATION_TABLE}
            >
                <Table2
                    numRows={rows.length}
                    columnWidths={COLUMNS.map((column) => column.width)}
                    enableRowResizing={false}
                    enableRowHeader={false}
                    cellRendererDependencies={[rows, showHex, operationNamesById]}
                >
                    {COLUMNS.map((column) => (
                        <Column
                            key={column.key}
                            name={column.name}
                            cellRenderer={renderCell(column.key)}
                            columnHeaderCellRenderer={() => renderHeader(column)}
                        />
                    ))}
                </Table2>
            </div>
        </HotkeysProvider>
    );
}

export default AllocationTable;
