// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useState } from 'react';
import classNames from 'classnames';
import { Button, Icon, Intent, PopoverPosition, Tooltip } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { useAtomValue } from 'jotai';
import { getTensorColor } from '../../functions/colorGenerator';
import { Tensor } from '../../model/APIData';
import { getMemoryAddress } from '../../functions/math';
import { toReadableLayout, toReadableShape, toReadableType } from '../../functions/formatting';
import { BufferType, BufferTypeLabel } from '../../model/BufferType';
import { useOperationRecords } from '../../hooks/useAPI';
import getNextAllocationOperation from '../../functions/getNextAllocationOperation';
import isValidNumber from '../../functions/isValidNumber';
import TensorVisualisationComponent from '../tensor-sharding-visualization/TensorVisualisationComponent';
import 'styles/components/TensorDetailsComponent.scss';
import { MAX_NUM_CONSUMERS } from '../../definitions/ProducersConsumers';
import GoldenTensorComparisonIndicator from '../GoldenTensorComparisonIndicator';
import MemoryTag from '../MemoryTag';
import useBufferFocus from '../../hooks/useBufferFocus';
import { showHexAtom } from '../../store/app';
import { isAddressRangeOutOfL1Zoom } from '../../functions/isAddressRangeVisibleInL1Zoom';
import { recordDrilldownOpened } from '../../functions/surfaceEvents';
import { DrilldownTarget } from '../../definitions/EventLogEvent';

export interface TensorDetailsComponentProps {
    tensor: Tensor;
    onTensorClick: (address?: number, tensorId?: number) => void;
    operationId: number;
    plotZoomRange: [number, number];
    userL1ZoomRange?: [number, number];
}

const TensorDetailsComponent = ({
    tensor,
    onTensorClick,
    operationId,
    plotZoomRange,
    userL1ZoomRange,
}: TensorDetailsComponentProps) => {
    const [overlayOpen, setOverlayOpen] = useState(false);
    const useHex = useAtomValue(showHexAtom);

    const { address } = tensor;
    const { data: operations } = useOperationRecords();
    const nextAllocationOperationId = operations ? getNextAllocationOperation(tensor, operations)?.id : null;
    const { selectedTensorId } = useBufferFocus();
    const isTensorOutOfL1ZoomRange =
        tensor.buffer_type === BufferType.L1 &&
        tensor.address !== null &&
        isAddressRangeOutOfL1Zoom(tensor.address, tensor.address + Math.max(tensor.size ?? 0, 0), userL1ZoomRange);

    const shardSpec = tensor.memory_config?.shard_spec;

    return (
        <div
            className={classNames('tensor-item', {
                active: tensor.id === selectedTensorId,
                dimmed: isTensorOutOfL1ZoomRange || (selectedTensorId !== null && tensor.id !== selectedTensorId),
            })}
        >
            <div className='tensor-header'>
                <button
                    type='button'
                    className='tensor-name'
                    onClick={() => onTensorClick(tensor.address ?? undefined, tensor.id)}
                >
                    <div
                        className={classNames('memory-color-block', {
                            'empty-tensor': tensor.address === null,
                        })}
                        style={{
                            backgroundColor: getTensorColor(tensor.id),
                        }}
                    />
                    <h4>Tensor ID: {tensor.id}</h4>
                    {tensor.operationIdentifier && <h5>{tensor.operationIdentifier}</h5>}
                </button>

                {(tensor.consumers.length > MAX_NUM_CONSUMERS || tensor.producers.length > MAX_NUM_CONSUMERS) && (
                    <Tooltip
                        content='Unusually high number of consumers'
                        position={PopoverPosition.TOP}
                        className='warning-icon'
                    >
                        <Icon
                            icon={IconNames.ISSUE}
                            intent={Intent.DANGER}
                            title='Unusually high number of consumers'
                        />
                    </Tooltip>
                )}

                {isValidNumber(nextAllocationOperationId) && isValidNumber(address) && operations ? (
                    <Tooltip
                        content={`Next allocation of ${getMemoryAddress(address, useHex)} in ${nextAllocationOperationId} ${operations.find((operation) => operation.id === nextAllocationOperationId)?.name}(+${nextAllocationOperationId - operationId} operations)`}
                        placement={PopoverPosition.TOP}
                    >
                        <Icon
                            icon={IconNames.INFO_SIGN}
                            title={`Next allocation of ${getMemoryAddress(address, useHex)} in ${nextAllocationOperationId} ${operations.find((operation) => operation.id === nextAllocationOperationId)?.name}(+${nextAllocationOperationId - operationId} operations)`}
                        />
                    </Tooltip>
                ) : null}

                {overlayOpen && address !== null && tensor.buffer_type !== null && (
                    <TensorVisualisationComponent
                        title={`${BufferTypeLabel[tensor.buffer_type]} ${toReadableShape(tensor.shape)} ${toReadableType(tensor.dtype)} ${tensor.operationIdentifier} Tensor ${tensor.id}`}
                        operationId={operationId}
                        address={address}
                        bufferType={tensor.buffer_type}
                        isOpen={overlayOpen}
                        onClose={() => setOverlayOpen(false)}
                        plotZoomRange={plotZoomRange}
                        tensorId={tensor.id}
                    />
                )}
            </div>

            <div className='tensor-meta'>
                <p>
                    Address: <strong>{getMemoryAddress(tensor.address, useHex)}</strong>
                </p>
                {tensor.buffer_type !== null && (
                    <p>
                        Buffer type: <MemoryTag memory={BufferTypeLabel[tensor.buffer_type]} />
                    </p>
                )}
                <p>
                    Shape:<strong> {toReadableShape(tensor.shape)}</strong>
                </p>
                <p>
                    Type:<strong> {toReadableType(tensor.dtype)}</strong>
                </p>
                <p>
                    Layout:<strong> {toReadableLayout(tensor.layout)}</strong>
                </p>
                <p>
                    {tensor.memory_config?.memory_layout && (
                        <>
                            Memory:<strong> {toReadableLayout(tensor.memory_config.memory_layout)}</strong>
                        </>
                    )}
                </p>
                {shardSpec ? (
                    <>
                        <p>
                            Sharding: <strong>{typeof shardSpec === 'string' ? shardSpec : null}</strong>
                        </p>

                        {typeof shardSpec === 'object' ? (
                            <ul className='shard-spec'>
                                {Object.entries(shardSpec).map(([prop, value]) => (
                                    <li key={value}>
                                        {prop}=<em>{typeof value !== 'string' ? JSON.stringify(value) : value}</em>
                                    </li>
                                ))}
                            </ul>
                        ) : null}
                    </>
                ) : null}
                {tensor.comparison?.global ? (
                    <>
                        <GoldenTensorComparisonIndicator
                            label='Actual PCC:'
                            value={tensor.comparison.global.actual_pcc}
                        />
                        <GoldenTensorComparisonIndicator
                            label='Desired PCC:'
                            value={tensor.comparison.global.desired_pcc}
                        />
                    </>
                ) : null}
                {tensor.buffer_type === BufferType.L1 && (
                    <Button
                        className='right-icon-small'
                        text='Tensor allocation per core'
                        icon={IconNames.FLOW_LINEAR}
                        intent={Intent.PRIMARY}
                        onClick={() => {
                            setOverlayOpen(true);
                            recordDrilldownOpened(DrilldownTarget.TENSOR_DETAILS);
                        }}
                        endIcon={IconNames.OPEN_APPLICATION}
                    />
                )}
            </div>
        </div>
    );
};

export default TensorDetailsComponent;
