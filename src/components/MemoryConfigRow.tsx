// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { toReadableLayout } from '../functions/formatting';
import { MemoryKeys, NdShardSpec, ShardSpec } from '../model/MemoryConfig';
import { getMemoryConfigHeader } from '../functions/parseMemoryConfig';

interface MemoryConfigRowProps {
    header: string;
    // Null where the backend parsed no value, such as a config with no memory layout.
    value: string | ShardSpec | NdShardSpec | null;
}

const MemoryConfigRow = ({ header, value }: MemoryConfigRowProps) => {
    return (
        <tr>
            {typeof value === 'object' && value !== null ? (
                <>
                    <th>{getMemoryConfigHeader(header as MemoryKeys)}</th>
                    <td>
                        <table className='ttnn-table alt-two-tone-rows'>
                            <tbody>
                                {Object.entries(value).map(([innerKey, innerValue]) =>
                                    innerValue !== undefined ? (
                                        <tr key={innerKey}>
                                            <th>{getMemoryConfigHeader(innerKey as MemoryKeys)}</th>
                                            <td>
                                                {typeof innerValue !== 'string'
                                                    ? JSON.stringify(innerValue)
                                                    : innerValue}
                                            </td>
                                        </tr>
                                    ) : null,
                                )}
                            </tbody>
                        </table>
                    </td>
                </>
            ) : (
                <>
                    <th>{getMemoryConfigHeader(header as MemoryKeys)}</th>
                    <td>{header === 'memory_layout' && typeof value === 'string' ? toReadableLayout(value) : value}</td>
                </>
            )}
        </tr>
    );
};

export default MemoryConfigRow;
