// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { DeviceArchitecture } from '../definitions/DeviceArchitecture';
import { NPEData, NPE_LINK, TimestepData, UNKNOWN_LINK_DEMAND } from '../model/NPEModel';
import { stringToArchitecture } from './stringToArchitecture';

// Mirrors `backend/ttnn_visualizer/npe_link_demand.py`, which converts every trace the
// server reads and says why each rule is as it is. This is for a trace the browser parses
// itself: hosted mode's, and the bundled demos. #2826
export const ARCHITECTURE_LINK_BANDWIDTH: Partial<Record<DeviceArchitecture, number>> = {
    [DeviceArchitecture.WORMHOLE]: 30.0,
    [DeviceArchitecture.BLACKHOLE]: 60.9,
};

const DIRECTIONS = ['NORTH', 'SOUTH', 'EAST', 'WEST'];
const DECIMALS_SCALE = 1000;

const largest = (figures: unknown[]): number =>
    figures.reduce<number>((most, figure) => (typeof figure === 'number' && figure > most ? figure : most), 0);

const getNocLinkBandwidth = (name: string, maximum: unknown, rows: TimestepData['link_demand']): number | null => {
    const percent = largest([maximum]);
    if (percent === 0) {
        return null;
    }
    const links = DIRECTIONS.map((direction) => `${name}_${direction}`);
    const routerLinks = rows.filter((row) => links.includes(row?.[NPE_LINK.NOC_ID]));
    const bandwidth = (largest(routerLinks.map((row) => row[NPE_LINK.DEMAND])) * 100) / percent;
    return bandwidth > 0 && Number.isFinite(bandwidth) ? bandwidth : null;
};

const getTimestepLinkBandwidth = (timestep: TimestepData | null): number | null => {
    if (!timestep?.noc || !Array.isArray(timestep.link_demand)) {
        return null;
    }
    for (const [name, noc] of Object.entries(timestep.noc)) {
        const bandwidth = getNocLinkBandwidth(name, noc?.max_link_demand, timestep.link_demand);
        if (bandwidth !== null) {
            return bandwidth;
        }
    }
    return null;
};

const getLinkBandwidth = (trace: NPEData): number | null => {
    for (const timestep of trace.timestep_data) {
        const bandwidth = getTimestepLinkBandwidth(timestep);
        if (bandwidth !== null) {
            return bandwidth;
        }
    }
    return ARCHITECTURE_LINK_BANDWIDTH[stringToArchitecture(trace.common_info?.arch)] ?? null;
};

/**
 * Rewrites a trace's link demand from bytes per cycle to percent of a link's bandwidth.
 *
 * In place, as a trace can be hundreds of megabytes, so call it once on a trace just parsed.
 * What is not a trace is returned as it is, for `validateNpeData` to refuse.
 */
export const convertLinkDemand = (trace: NPEData): NPEData => {
    if (!Array.isArray(trace?.timestep_data)) {
        return trace;
    }
    const bandwidth = getLinkBandwidth(trace);
    // NaN makes every product no number, as a demand past what a float holds does.
    const scale = bandwidth === null ? NaN : (100 * DECIMALS_SCALE) / bandwidth;
    trace.timestep_data.forEach((timestep) => {
        if (!Array.isArray(timestep?.link_demand)) {
            return;
        }
        timestep.link_demand.forEach((row) => {
            if (typeof row?.[NPE_LINK.DEMAND] === 'number') {
                const scaled = row[NPE_LINK.DEMAND] * scale + 0.5;
                row[NPE_LINK.DEMAND] = Number.isFinite(scaled)
                    ? Math.floor(scaled) / DECIMALS_SCALE
                    : UNKNOWN_LINK_DEMAND;
            }
        });
    });
    return trace;
};
