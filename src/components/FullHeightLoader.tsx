// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import LoadingSpinner from './LoadingSpinner';

interface FullHeightLoaderProps {
    // What is loading, announced to screen readers: the spinner itself is only animated dots
    label: string;
    testId?: string;
}

// A spinner centred in the page area, for a page or view that has nothing to show until it loads.
function FullHeightLoader({ label, testId }: FullHeightLoaderProps) {
    return (
        <div
            className='full-height-loader'
            role='status'
            aria-label={label}
            data-testid={testId}
        >
            <LoadingSpinner />
        </div>
    );
}

export default FullHeightLoader;
