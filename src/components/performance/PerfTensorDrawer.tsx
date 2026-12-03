// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Button, Drawer, DrawerSize, Intent, Spinner, SpinnerSize } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { useAtom } from 'jotai';
import { useMemo } from 'react';
import { useNavigate } from 'react-router';
import 'styles/components/PerfTensorDrawer.scss';
import { TypedPerfTableRow } from '../../model/PerfTable';
import ROUTES from '../../definitions/Routes';
import { TEST_IDS } from '../../definitions/TestIds';
import { StackTraceLanguage } from '../../definitions/StackTrace';
import {
    NO_LINKED_OPERATION_TEXT,
    OPERATION_TENSORS_LOADING_TEXT,
    OPERATION_TENSORS_UNAVAILABLE_TEXT,
} from '../../definitions/PerfTable';
import isValidNumber from '../../functions/isValidNumber';
import { useOperationDetailQuery, useOperationSummaries } from '../../hooks/useAPI';
import { selectedPerfRowIdAtom } from '../../store/app';
import PerfTensorPanel from './PerfTensorPanel';
import SourceFileButton from '../operation-details/SourceFileButton';
import { summarySourceData } from '../../functions/stackTraceSource';
import useOperationLabels from '../../hooks/useOperationLabels';

interface PerfTensorDrawerProps {
    rows: TypedPerfTableRow[];
}

function PerfTensorDrawer({ rows }: PerfTensorDrawerProps) {
    const [selectedPerfRowId, setSelectedPerfRowId] = useAtom(selectedPerfRowIdAtom);
    const { data: operationSummaries } = useOperationSummaries();
    // The producer and consumer links label each operation by its summary. #2460
    const operationLabels = useOperationLabels();
    const operations = useMemo(() => [...(operationLabels?.values() ?? [])], [operationLabels]);
    const navigate = useNavigate();

    const selectedRow = rows.find((row) => row.id === selectedPerfRowId) ?? null;
    const matchedOperation = isValidNumber(selectedRow?.op)
        ? (operationSummaries?.find((operation) => operation.id === selectedRow.op) ?? null)
        : null;
    // Only the selected operation's tensors and trace, read once a row is picked; a null id
    // requests nothing. Shares its cache with the Operation Details route.
    const {
        data: operationDetail,
        isLoading: isDetailLoading,
        isError: isDetailError,
    } = useOperationDetailQuery(matchedOperation?.id ?? null);
    const loadedDetail = matchedOperation && operationDetail?.id === matchedOperation.id ? operationDetail : null;
    // From the summary, so the button shows before the detail loads and if it fails; its file,
    // line and source file id are all the same trace's.
    const matchedOperationSourceData = matchedOperation ? summarySourceData(matchedOperation) : null;

    const handleClose = () => {
        setSelectedPerfRowId(null);
    };

    return (
        <Drawer
            isOpen={selectedRow !== null}
            onClose={handleClose}
            title={
                selectedRow ? (
                    <span className='perf-tensor-drawer-title'>
                        {matchedOperation?.id} {matchedOperation?.name}
                    </span>
                ) : (
                    'Tensor details'
                )
            }
            size={DrawerSize.SMALL}
            className='perf-tensor-drawer'
        >
            <div
                className='perf-tensor-drawer-content'
                data-testid={TEST_IDS.PERF_TENSOR_DRAWER}
            >
                {matchedOperation ? (
                    <>
                        <p className='perf-tensor-drawer-op-link'>
                            <Button
                                className='navigate-button'
                                endIcon={IconNames.SEGMENTED_CONTROL}
                                intent={Intent.PRIMARY}
                                onClick={() => navigate(`${ROUTES.OPERATIONS}/${matchedOperation.id}`)}
                            >
                                Memory Details
                            </Button>
                            {matchedOperationSourceData && (
                                <SourceFileButton
                                    filePath={matchedOperationSourceData.filePath}
                                    sourceFileId={matchedOperation?.stack_trace_source_file_id ?? null}
                                    lineNumber={matchedOperationSourceData.lineNumber}
                                    language={StackTraceLanguage.PYTHON}
                                    testId={TEST_IDS.SHOW_OPERATION_SOURCE_BUTTON}
                                    ariaLabel={`View source for operation ${matchedOperation?.id} ${matchedOperation?.name}`}
                                    eagerProbe
                                />
                            )}
                        </p>

                        {loadedDetail && (
                            <PerfTensorPanel
                                operation={loadedDetail}
                                operations={operations}
                            />
                        )}
                        {!loadedDetail && isDetailLoading && (
                            <Spinner
                                size={SpinnerSize.SMALL}
                                aria-label={OPERATION_TENSORS_LOADING_TEXT}
                            />
                        )}
                        {!loadedDetail && isDetailError && (
                            <p className='perf-tensor-drawer-empty'>
                                <em>{OPERATION_TENSORS_UNAVAILABLE_TEXT}.</em>
                            </p>
                        )}
                    </>
                ) : (
                    <p className='perf-tensor-drawer-empty'>
                        <em>{NO_LINKED_OPERATION_TEXT}.</em>
                    </p>
                )}
            </div>
        </Drawer>
    );
}

export default PerfTensorDrawer;
