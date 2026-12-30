// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { DeviceArchitecture } from '../definitions/DeviceArchitecture';
import { NPEData, NPE_LINK, TimestepData, UNKNOWN_LINK_DEMAND } from '../model/NPEModel';
import { stringToArchitecture } from './stringToArchitecture';

// Mirrors `backend/ttnn_visualizer/npe_link_demand.py`, which converts every trace the
// server reads and says why each rule is as it is. This is for a trace the browser parses
// itself: hosted mode's, and the bundled demos. #2826
const ARCHITECTURE_LINK_BANDWIDTH: Partial<Record<DeviceArchitecture, number>> = {
    [DeviceArchitecture.WORMHOLE]: 30.0,
    [DeviceArchitecture.BLACKHOLE]: 60.9,
};

const DIRECTIONS = ['NORTH', 'SOUTH', 'EAST', 'WEST'];
const DECIMALS_SCALE = 1000;

const getBusiestByNoc = (rows: TimestepData['link_demand']): Map<string, number> => {
    const busiestByNoc = new Map<string, number>();
    rows.forEach((row) => {
        const link: unknown = row?.[NPE_LINK.NOC_ID];
        const demand: unknown = row?.[NPE_LINK.DEMAND];
        if (typeof link !== 'string' || typeof demand !== 'number') {
            return;
        }
        const separator = link.lastIndexOf('_');
        if (separator === -1 || !DIRECTIONS.includes(link.slice(separator + 1))) {
            return;
        }
        const noc = link.slice(0, separator);
        if (demand > (busiestByNoc.get(noc) ?? 0)) {
            busiestByNoc.set(noc, demand);
        }
    });
    return busiestByNoc;
};

const getTimestepLinkBandwidth = (timestep: TimestepData | null): number | null => {
    if (!timestep?.noc || !Array.isArray(timestep.link_demand)) {
        return null;
    }
    let busiestByNoc: Map<string, number> | null = null;
    for (const [name, noc] of Object.entries(timestep.noc)) {
        const percent: unknown = noc?.max_link_demand;
        if (typeof percent === 'number' && percent > 0) {
            busiestByNoc ??= getBusiestByNoc(timestep.link_demand);
            const bandwidth = ((busiestByNoc.get(name) ?? 0) * 100) / percent;
            if (bandwidth > 0 && Number.isFinite(bandwidth)) {
                return bandwidth;
            }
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
