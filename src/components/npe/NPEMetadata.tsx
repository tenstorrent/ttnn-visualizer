// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { PopoverPosition, Tooltip } from '@blueprintjs/core';
import { CommonInfo, NPE_KPI, NPE_KPI_METADATA } from '../../model/NPEModel';
import Collapsible from '../Collapsible';

interface NPEMetadataProps {
    info?: CommonInfo;
    numTransfers: number;
}

const NPEMetadata = ({ info, numTransfers }: NPEMetadataProps) => {
    const hasKey = (key: keyof CommonInfo) => {
        return NPE_KPI_METADATA[key] !== undefined && NPE_KPI_METADATA[key] !== null;
    };
    const formatMetadataValue = (key: keyof CommonInfo, value: string | number) => {
        const KPI: NPE_KPI | null = NPE_KPI_METADATA[key];
        if (!KPI) {
            return null;
        }
        const kpi = NPE_KPI_METADATA[key] as NPE_KPI;
        const unit = kpi.units;
        const decimals = kpi.decimals !== undefined ? kpi.decimals : 2;
        return `${typeof value === 'number' ? Number(value).toFixed(decimals) : value}${unit}`;
    };
    const formatMetadataLabel = (key: keyof CommonInfo) => {
        const KPI: NPE_KPI | null = NPE_KPI_METADATA[key];
        if (!KPI) {
            return null;
        }
        const { label, description } = KPI;
        return (
            <Tooltip
                content={<div className='npe-kpi-tooltip'>{description}</div>}
                placement={PopoverPosition.LEFT}
            >
                {/* Screen readers don't read the tooltip, so they get the same text as a description. */}
                <span aria-description={description}>{label ? `${label}: ` : key}</span>
            </Tooltip>
        );
    };

    return (
        <div className='metadata'>
            <Collapsible
                label={<h2 className='title'>Run summary</h2>}
                isOpen
            >
                <div>
                    {info &&
                        (Object.keys(info) as (keyof CommonInfo)[]).map((key) => {
                            if (hasKey(key) && info[key] !== undefined) {
                                return (
                                    <div key={key}>
                                        <span>{formatMetadataLabel(key)} </span>
                                        <span>{formatMetadataValue(key, info[key])}</span>
                                    </div>
                                );
                            }
                            return null;
                        })}
                </div>
                <hr />
                <div>
                    <span>Active transfers: </span>
                    <span>{numTransfers}</span>
                </div>
            </Collapsible>
        </div>
    );
};
export default NPEMetadata;
