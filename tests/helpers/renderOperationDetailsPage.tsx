// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Suspense } from 'react';
import { render } from '@testing-library/react';
import OperationDetailsComponent from '../../src/components/operation-details/OperationDetailsComponent';
import FullHeightLoader from '../../src/components/FullHeightLoader';
import { TEST_IDS } from '../../src/definitions/TestIds';
import { TestProviders } from './TestProviders';

// The page's own boundary stands in for Layout's, so a suspension that escaped the dialog's would show.
const operationDetailsPage = () => (
    <TestProviders>
        <Suspense
            fallback={
                <FullHeightLoader
                    label='Loading page'
                    testId={TEST_IDS.ROUTE_LOADING_FALLBACK}
                />
            }
        >
            <OperationDetailsComponent operationId={1} />
        </Suspense>
    </TestProviders>
);

export const renderOperationDetailsPage = () => {
    const result = render(operationDetailsPage());

    return { ...result, rerenderPage: () => result.rerender(operationDetailsPage()) };
};
