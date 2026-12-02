// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { toReadableLayout } from '../functions/formatting';
import { MemoryKeys, NdShardSpec, ShardSpec } from '../model/MemoryConfig';
import { getMemoryConfigHeader } from '../functions/parseMemoryConfig';

interface MemoryConfigRowProps {
    header: string;
    value: string | ShardSpec | NdShardSpec;
}

const MemoryConfigRow = ({ header, value }: MemoryConfigRowProps) => {
    return (
        <tr>
            {typeof value === 'object' ? (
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
                    <td>
                        {header === 'memory_layout' && typeof value === 'string'
                            ? toReadableLayout(value)
                            : (value as string)}
                    </td>
                </>
            )}
        </tr>
    );
};

export default MemoryConfigRow;
