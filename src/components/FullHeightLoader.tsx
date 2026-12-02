// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import LoadingSpinner from './LoadingSpinner';

interface FullHeightLoaderProps {
    // What is loading, as the status region's accessible name: the spinner itself is only animated dots.
    // A region inserted with its content already in place is not reliably announced, so this names it
    // for anyone who reaches it rather than promising an announcement.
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
