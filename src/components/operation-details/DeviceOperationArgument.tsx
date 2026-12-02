// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import hljs from '../../functions/highlightSource';
import {
    DeviceArgumentKind,
    DeviceTensorSummary,
    parseDeviceOperationArgument,
} from '../../functions/parseDeviceOperationArgument';
import { toReadableType } from '../../functions/formatting';
import { DeviceMemoryConfig } from '../../model/MemoryConfig';
import { TEST_IDS } from '../../definitions/TestIds';
import Collapsible from '../Collapsible';
import MemoryConfigRow from '../MemoryConfigRow';

const RAW_ARGUMENT_LABEL = 'Raw';
const TENSOR_CAPTION = 'Tensor';
const MEMORY_CONFIG_CAPTION = 'MemoryConfig';
const SHAPE_HEADER = 'Shape';
const DTYPE_HEADER = 'DataType';

interface MemoryConfigRowsProps {
    memoryConfig: DeviceMemoryConfig;
}

// Rows in a fixed order rather than by key order, so a parser change cannot reorder them.
const MemoryConfigRows = ({ memoryConfig }: MemoryConfigRowsProps) => (
    <>
        <MemoryConfigRow
            header='memory_layout'
            value={memoryConfig.memory_layout}
        />
        <MemoryConfigRow
            header='buffer_type'
            value={memoryConfig.buffer_type}
        />
        <MemoryConfigRow
            header='shard_spec'
            value={memoryConfig.shard_spec}
        />
        {memoryConfig.nd_shard_spec && (
            <MemoryConfigRow
                header='nd_shard_spec'
                value={memoryConfig.nd_shard_spec}
            />
        )}
    </>
);

interface ArgumentTableProps {
    caption: string;
    tensor?: DeviceTensorSummary;
    memoryConfig: DeviceMemoryConfig | null;
}

const ArgumentTable = ({ caption, tensor, memoryConfig }: ArgumentTableProps) => (
    <table
        className='ttnn-table alt-two-tone-rows argument-table'
        data-testid={TEST_IDS.DEVICE_OPERATION_ARGUMENT_TABLE}
    >
        <caption>{caption}</caption>
        <tbody>
            {tensor?.shape && (
                <tr>
                    <th>{SHAPE_HEADER}</th>
                    <td>{tensor.shape}</td>
                </tr>
            )}
            {tensor?.dtype && (
                <tr>
                    <th>{DTYPE_HEADER}</th>
                    <td>{toReadableType(tensor.dtype)}</td>
                </tr>
            )}
            {memoryConfig && <MemoryConfigRows memoryConfig={memoryConfig} />}
        </tbody>
    </table>
);

interface DeviceOperationArgumentProps {
    argument: string;
}

const DeviceOperationArgument = ({ argument }: DeviceOperationArgumentProps) => {
    const parsed = useMemo(() => parseDeviceOperationArgument(argument), [argument]);
    const highlightedHtml = useMemo(
        () =>
            hljs.highlight(
                argument //
                    .replaceAll('=', ' = ')
                    .replaceAll(',', ', '),
                {
                    language: 'cpp',
                },
            ).value,
        [argument],
    );

    const rawCode = (
        <code
            className='arg'
            // eslint-disable-next-line react/no-danger
            dangerouslySetInnerHTML={{
                __html: highlightedHtml,
            }}
        />
    );

    if (parsed.kind === DeviceArgumentKind.UNPARSED) {
        return <div data-testid={TEST_IDS.DEVICE_OPERATION_ARGUMENT}>{rawCode}</div>;
    }

    return (
        <div data-testid={TEST_IDS.DEVICE_OPERATION_ARGUMENT}>
            {parsed.label && <h4 className='argument-label'>{parsed.label}</h4>}
            <div className='argument-tables'>
                {parsed.kind === DeviceArgumentKind.TENSORS
                    ? parsed.tensors.map((tensor, index) => (
                          <ArgumentTable
                              key={`${TENSOR_CAPTION} ${index + 1}`}
                              caption={`${TENSOR_CAPTION} ${index + 1}`}
                              tensor={tensor}
                              memoryConfig={tensor.memoryConfig}
                          />
                      ))
                    : parsed.memoryConfigs.map((memoryConfig, index) => (
                          <ArgumentTable
                              key={`${MEMORY_CONFIG_CAPTION} ${index + 1}`}
                              caption={
                                  parsed.memoryConfigs.length > 1
                                      ? `${MEMORY_CONFIG_CAPTION} ${index + 1}`
                                      : MEMORY_CONFIG_CAPTION
                              }
                              memoryConfig={memoryConfig}
                          />
                      ))}
            </div>
            <Collapsible
                label={RAW_ARGUMENT_LABEL}
                isOpen={false}
            >
                {rawCode}
            </Collapsible>
        </div>
    );
};

export default DeviceOperationArgument;
