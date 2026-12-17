// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useParams } from 'react-router';
import { Helmet } from 'react-helmet-async';
import OperationDetailsComponent from '../components/operation-details/OperationDetailsComponent';
import getOperationIdFromRoute from '../functions/getOperationIdFromRoute';
import { useOperationDetails } from '../hooks/useAPI';
import { OperationDetailsData } from '../model/APIData';

export default function OperationDetails() {
    const { operationId } = useParams();
    const parsedOperationId = getOperationIdFromRoute(operationId);

    // A segment that names no operation is answered here, before any hook can key a query on it.
    if (parsedOperationId === null) {
        return (
            <>
                <Helmet title={getNotFoundTitle(operationId)} />
                <h3 className='not-found-message'>Operation {operationId} not found</h3>
            </>
        );
    }

    return <NamedOperationDetails operationId={parsedOperationId} />;
}

interface NamedOperationDetailsProps {
    operationId: number;
}

function NamedOperationDetails({ operationId }: NamedOperationDetailsProps) {
    const {
        operationDetails: { data: operationDetails, status },
    } = useOperationDetails(operationId);
    const title = getTitle(status, operationId, operationDetails);

    return (
        <>
            {title ? <Helmet title={title} /> : null}
            <OperationDetailsComponent operationId={operationId} />
        </>
    );
}

const getNotFoundTitle = (operationId: number | string | undefined) => `Not found Operation ${operationId ?? ''}`;

const getTitle = (status: string, operationId: number, operationDetails?: OperationDetailsData) => {
    if (status === 'error') {
        return getNotFoundTitle(operationId);
    }

    if (status === 'success' && operationDetails) {
        return `${operationId} ${operationDetails.name}`;
    }

    return '';
};
