// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Link, useParams } from 'react-router';
import { Helmet } from 'react-helmet-async';
import OperationDetailsComponent from '../components/operation-details/OperationDetailsComponent';
import ROUTES from '../definitions/Routes';
import getOperationIdFromRoute from '../functions/getOperationIdFromRoute';
import { useOperationDetails } from '../hooks/useAPI';
import { OperationDetailsData } from '../model/APIData';

export default function OperationDetails() {
    const { operationId } = useParams();
    const parsedOperationId = getOperationIdFromRoute(operationId);

    // A segment that names no operation is answered here, before any hook can key a query on it.
    // The way back to the list stands in for the toolbar an unknown numeric id gets, which needs
    // a numeric id to step from.
    if (parsedOperationId === null) {
        return (
            <>
                <Helmet title={getNotFoundTitle(operationId)} />
                <h3 className='not-found-message'>Operation {operationId} not found</h3>
                <Link to={ROUTES.OPERATIONS}>View operations list</Link>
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
