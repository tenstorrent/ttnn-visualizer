// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useState } from 'react';
import { useAtomValue } from 'jotai';
import { Button, ButtonVariant, Icon, Switch, Tag } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import classNames from 'classnames';
import {
    LinkUtilization,
    NPE_LINK,
    NoCID,
    NoCTransfer,
    NoCType,
    SelectedNode,
    UNKNOWN_LINK_DEMAND,
} from '../../model/NPEModel';
import { calculateLinkCongestionColor, getRouteColor } from './drawingApi';
import { formatMemorySize, formatPercentage } from '../../functions/math';
import { TRANSFER_PERCENTAGES_NOTE } from '../../definitions/NPEData';
import 'styles/components/ActiveTransferDetails.scss';
import { altCongestionColorsAtom } from '../../store/app';

const ActiveTransferDetails = ({
    groupedTransfersByNoCID,
    selectedNode,
    showActiveTransfers,
    highlightedTransfer,
    setHighlightedTransfer,
    congestionData,
    highlightedRoute,
    setHighlightedRoute,
    isOpen,
    // eslint-disable-next-line @typescript-eslint/no-unused-vars
    nocType, // this may or may not be used in the future
}: {
    groupedTransfersByNoCID: Record<NoCID, NoCTransfer[]>;
    selectedNode: SelectedNode | null;
    showActiveTransfers: (route: LinkUtilization | null, index?: number) => void;
    highlightedTransfer: NoCTransfer | null;
    setHighlightedTransfer: (transfer: NoCTransfer | null) => void;
    congestionData: LinkUtilization[];
    highlightedRoute: number | null;
    setHighlightedRoute: (route: number | null) => void;
    nocType: NoCType | null;
    isOpen: boolean;
}) => {
    const altCongestionColors = useAtomValue(altCongestionColorsAtom);
    const hasData = Object.keys(groupedTransfersByNoCID).length !== 0;
    const [showRoutes, setShowRoutes] = useState(false);

    return (
        <aside
            className={classNames('side-data', {
                'is-open': isOpen,
            })}
        >
            {hasData && (
                <>
                    <h3 className='active-transfer-details-title'>
                        <span>Active transfers through {selectedNode?.coords.join('-')}</span>
                        <Button
                            aria-label='Close active transfers'
                            variant={ButtonVariant.MINIMAL}
                            icon={IconNames.CROSS}
                            onClick={() => showActiveTransfers(null)}
                        />
                    </h3>
                    <h4 className='active-transfer-details-title'>
                        <Switch
                            labelElement={
                                <>
                                    <Icon icon={IconNames.FLOW_LINEAR} /> Show individual routes
                                </>
                            }
                            checked={showRoutes}
                            onChange={() => setShowRoutes(!showRoutes)}
                        />
                    </h4>
                    <div className='wrapper'>
                        <p className='npe-source-note'>{TRANSFER_PERCENTAGES_NOTE}</p>
                        {Object.entries(groupedTransfersByNoCID).map(([nocId, localTransferList]) => {
                            const nocData = congestionData.find((el) => el[NPE_LINK.NOC_ID] === nocId);
                            // tt-npe writes no row for a link its simulation asks nothing of, so one without a
                            // row is at 0% even where its bandwidth is unknown.
                            const congestion = nocData ? nocData[NPE_LINK.DEMAND] : 0;

                            return (
                                <div
                                    className='local-transfer-ctn'
                                    key={nocId}
                                >
                                    <h4 className='noc-id'>
                                        {nocId}
                                        <span
                                            className='color-square'
                                            style={{
                                                backgroundColor: calculateLinkCongestionColor(
                                                    congestion,
                                                    0,
                                                    altCongestionColors,
                                                ),
                                            }}
                                        />
                                        {congestion === UNKNOWN_LINK_DEMAND ? 'N/A' : formatPercentage(congestion)}
                                    </h4>

                                    {localTransferList.map((transfer) => (
                                        <div
                                            className='transfer-info'
                                            key={`${nocId}${transfer.id}`}
                                        >
                                            <div
                                                className='local-transfer'
                                                style={{
                                                    opacity:
                                                        highlightedTransfer === null || highlightedTransfer === transfer
                                                            ? 1
                                                            : 0.25,
                                                }}
                                                // TODO: Figure out the appropriate accessibility handling for mouse events
                                                // eslint-disable-next-line jsx-a11y/mouse-events-have-key-events
                                                onMouseOver={() => setHighlightedTransfer(transfer)}
                                                // eslint-disable-next-line jsx-a11y/mouse-events-have-key-events
                                                onMouseOut={() => setHighlightedTransfer(null)}
                                            >
                                                <div
                                                    className='color-square'
                                                    style={{
                                                        backgroundColor: getRouteColor(transfer.id),
                                                    }}
                                                />
                                                {transfer.id}
                                                <div className='transfer-src-dst'>
                                                    <span className='transfer-src'>{transfer.src.join('-')}</span>{' '}
                                                    <Icon
                                                        size={12}
                                                        icon={IconNames.ArrowRight}
                                                    />{' '}
                                                    <span className='transfer-dst'>
                                                        {transfer.dst.length === 1
                                                            ? transfer.dst[0].join('-')
                                                            : `${transfer.dst[0].join('-')} - ${transfer.dst[transfer.dst.length - 1].join('-')}`}
                                                    </span>
                                                </div>
                                                <div>{formatMemorySize(transfer.total_bytes, 2)}</div>
                                                <div>{transfer.noc_event_type}</div>
                                                {transfer.route[0].injection_rate.toFixed(2)} b/cycle
                                                <div className='transfer-properties'>
                                                    {transfer.fabric_event_type && (
                                                        <Tag
                                                            className='fabric-tag'
                                                            icon={IconNames.FLOW_LINEAR}
                                                            minimal
                                                        >
                                                            Fabric
                                                        </Tag>
                                                    )}

                                                    {transfer.zones && <ZoneDetails zones={transfer.zones} />}
                                                    {showRoutes && (
                                                        <ul className='routes'>
                                                            {transfer.route.map((route, index) => (
                                                                <li
                                                                    key={`${transfer.id}-${route.src}-${route.dst.join('-')}`}
                                                                    // eslint-disable-next-line jsx-a11y/mouse-events-have-key-events
                                                                    onMouseOver={() => setHighlightedRoute(index)}
                                                                    // eslint-disable-next-line jsx-a11y/mouse-events-have-key-events
                                                                    onMouseOut={() => setHighlightedRoute(null)}
                                                                    style={{
                                                                        opacity:
                                                                            highlightedRoute === null ||
                                                                            (highlightedRoute === index &&
                                                                                highlightedTransfer === transfer)
                                                                                ? 1
                                                                                : 0.5,
                                                                    }}
                                                                >
                                                                    <Icon icon={IconNames.FLOW_LINEAR} />
                                                                    {route.src.join('-')}
                                                                    <Icon
                                                                        size={11}
                                                                        icon={IconNames.ArrowRight}
                                                                    />{' '}
                                                                    {route.dst.length === 1
                                                                        ? route.dst[0].join('-')
                                                                        : `${route.dst[0].join('-')} - ${route.dst[route.dst.length - 1].join('-')}`}
                                                                </li>
                                                            ))}
                                                        </ul>
                                                    )}
                                                </div>
                                            </div>
                                        </div>
                                    ))}
                                </div>
                            );
                        })}
                    </div>
                </>
            )}
        </aside>
    );
};

interface ZoneDetailsProps {
    zones: string;
}

const ZoneDetails = ({ zones }: ZoneDetailsProps) => {
    const render = zones.split('/').map((zone: string, index: number) => (
        <Tag
            style={{ marginLeft: `${15 * index}px` }}
            key={zone}
            minimal
        >
            {zone}
        </Tag>
    ));
    return <div className='zones'>{render}</div>;
};
export default ActiveTransferDetails;
