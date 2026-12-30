// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { NPE_DRAM_BASIS, NPE_SIMULATION_BASIS } from '../definitions/FigureSources';
import { ClusterCoordinates } from './ClusterModel';

export interface CommonInfo {
    version: string;
    arch: string;
    congestion_model_name: string;
    cycles_per_timestep: number;
    mcast_write_link_util: number;
    device_name: string;
    dram_bw_util: number;
    link_demand: number;
    link_util: number;
    max_link_demand: number;
    num_cols: number;
    num_rows: number;
}

export interface NPE_KPI {
    units: string;
    label: string;
    description: string;
    decimals?: number;
}

export const NPE_KPI_METADATA = {
    version: null,
    arch: {
        units: '',
        label: 'Architecture',
        description: 'Architecture used (e.g. wormhole_b0, blackhole)',
    },
    congestion_model_name: {
        units: '',
        label: 'Congestion Model',
        description: 'Congestion model used in simulation to infer congestion (default: fast)',
    },
    cycles_per_timestep: {
        units: ' cycles',
        label: 'Device Cycles Per Timestep',
        description: 'How many cycles each simulation timestep/frame spans',
    },
    device_name: {
        units: '',
        label: 'Device Name',
        description: 'Device simulated (e.g. wormhole_b0, blackhole)',
    },
    dram_bw_util: {
        units: '%',
        label: 'DRAM Bandwidth Utilization',
        description: `DRAM read and write bandwidth over the traced time, as a percentage of DRAM's peak. ${NPE_DRAM_BASIS}`,
    },
    link_demand: {
        units: '%',
        label: 'NoC Link Demand',
        description: `Bandwidth the transfers asked for, as a percentage of what the NoC links can carry, averaged over all links and timesteps. A single link can pass 100%, so if this is higher than NoC Link Utilization, some links were congested. ${NPE_SIMULATION_BASIS}`,
    },
    link_util: {
        units: '%',
        label: 'NoC Link Utilization',
        description: `Bandwidth the NoC links carried, as a percentage of what they can carry, averaged over all links and timesteps. A single link stops at 100%, however much is asked of it. ${NPE_SIMULATION_BASIS}`,
    },
    max_link_demand: {
        units: '%',
        label: 'Max NoC Link Demand',
        description: `NoC Link Demand in the busiest timestep: the highest average over all links, not one link's peak. ${NPE_SIMULATION_BASIS}`,
    },
    mcast_write_link_util: {
        units: '%',
        label: 'Multicast Write Link Utilization',
        description: `NoC Link Utilization counting only multicast writes. ${NPE_SIMULATION_BASIS}`,
    },
    num_cols: {
        decimals: 0,
        units: '',
        label: 'Cols',
        description: 'Number of core columns on the device.',
    },
    num_rows: {
        decimals: 0,
        units: '',
        label: 'Rows',
        description: 'Number of core rows on the device.',
    },
};

type row = number;
type col = number;
type device_id = number;

type NoCTransferId = number;

export enum NoCType {
    NOC0 = 'NOC0',
    NOC1 = 'NOC1',
}

export enum EVENT_TYPE_FILTER {
    ALL_EVENTS,
    FABRIC_EVENTS,
    LOCAL_EVENTS,
}

export enum NoCID {
    NOC1_NORTH = 'NOC1_NORTH',
    NOC0_SOUTH = 'NOC0_SOUTH',
    NOC0_EAST = 'NOC0_EAST',
    NOC1_WEST = 'NOC1_WEST',
    NOC0_IN = 'NOC0_IN',
    NOC0_OUT = 'NOC0_OUT',
    NOC1_IN = 'NOC1_IN',
    NOC1_OUT = 'NOC1_OUT',
}

export enum FABRIC_EVENT_SCOPE_OPTIONS {
    BOTH,
    FABRIC,
    LOCAL,
}

export const FabricEventScopeColors: Record<FABRIC_EVENT_SCOPE_OPTIONS, string> = {
    [FABRIC_EVENT_SCOPE_OPTIONS.BOTH]: 'rgb(225,0,0)',
    [FABRIC_EVENT_SCOPE_OPTIONS.FABRIC]: 'rgb(255,234,0)',
    [FABRIC_EVENT_SCOPE_OPTIONS.LOCAL]: 'rgb(204,0,204)',
};

// The demand of a link whose bandwidth is unknown, and of an idle timestep. Drawn grey,
// and written as N/A.
export const UNKNOWN_LINK_DEMAND = -1;

export type LinkUtilization = [
    device_id: number,
    row: number,
    col: number,
    noc_id: NoCID,
    // Percentage of the link's bandwidth, past 100% if there is congestion. A trace file
    // has it in bytes per cycle, which `npe_link_demand.py` and `npeLinkDemand.ts` convert.
    demand: number,
    fabric_event_scope: FABRIC_EVENT_SCOPE_OPTIONS | undefined,
];
export type NoCLink = [device_id: number, row: number, col: number, noc_id: NoCID];
export type NPE_COORDINATES = [device_id: number, row: number, col: number];

export interface SelectedNode {
    index: number;
    coords: NPE_COORDINATES;
}

export interface NoCFlowBase {
    id: NoCTransferId | null;
    src: [device_id, row, col];
    dst: [[device_id, row, col]];
}

export interface NoCRoute extends NoCFlowBase {
    device_id: number;
    total_bytes: number;
    noc_event_type: '';
    noc_type: NoCType;
    injection_rate: number;
    start_cycle: number;
    end_cycle: number;
    links: NoCLink[];
}

export interface NoCTransfer extends NoCFlowBase {
    id: NoCTransferId;
    total_bytes: number;
    noc_event_type: '';
    fabric_event_type: boolean;
    start_cycle: number;
    end_cycle: number;
    route: NoCRoute[];
    zones?: string;
}

export interface TimestepData {
    start_cycle: number;
    end_cycle: number;
    active_transfers: NoCTransferId[];
    link_demand: LinkUtilization[];
    // Percentage, of the step's busiest link. The server works it out, as the timeline
    // "worst" row fallback when `link_demand` is windowed-out (#861).
    max_link_demand?: number;
    avg_link_demand: number; // percentage
    avg_link_util: number; // percentage
    mcast_write_link_util: number;
    noc: {
        [K in NoCType]: {
            avg_link_demand: number; //  percentage
            avg_link_util: number; // percentage
            // Percentage, of the NoC's busiest link between routers. Older traces lack it.
            max_link_demand?: number;
        };
    };
}

// Columnar summary wire contract (#861): the keys backing NpeTimestepColumns.
// Single source of truth so the type, the client-side shape guard, and the
// skeleton builder can't drift apart.
export const NPE_SUMMARY_COLUMN_KEYS = [
    'start_cycle',
    'end_cycle',
    'avg_link_demand',
    'avg_link_util',
    'max_link_demand',
    'mcast_write_link_util',
    'active_count',
] as const;

// Per-step aggregates for the timeline heat bar / scrubber, sent as parallel
// arrays (columnar) rather than one object per step so the ~54k-step summary
// stays small (#861). Index each array by timestep `t`; `link_demand` and
// transfers are fetched per window.
export type NpeTimestepColumns = {
    [K in (typeof NPE_SUMMARY_COLUMN_KEYS)[number]]: number[];
};

export interface NpeSummary {
    common_info: CommonInfo;
    // Carried through the index so the windowed path resolves the same descriptor
    // the whole-file path does. `null` when the report supplied none. See #1776.
    soc_descriptor?: unknown;
    chips: NPEData['chips'];
    zones?: NPERootZone[];
    // Whether any transfer in the whole trace is a fabric event. A window holds only
    // its own transfers, so the event filter cannot decide this from one. #2356
    has_fabric_events: boolean;
    n_timesteps: number;
    timesteps: NpeTimestepColumns;
}

export type NpeWindowTimestep = Omit<TimestepData, 'start_cycle' | 'end_cycle'>;

export interface NpeWindow {
    t: number;
    timestep: NpeWindowTimestep;
    transfers: NoCTransfer[];
}

export interface NPEData {
    common_info: CommonInfo;
    noc_transfers: NoCTransfer[];
    timestep_data: TimestepData[];
    zones?: NPERootZone[];
    chips: {
        [key: device_id]: ClusterCoordinates;
    };
    // Optional report-supplied SoC descriptor, taking precedence over the baked
    // lookup keyed on `common_info.arch`. Typed `unknown` on purpose: it arrives
    // from a file we do not control, so `parseSocDescriptorOverride` validates it
    // rather than a cast asserting the shape. See #1776.
    soc_descriptor?: unknown;
}

export interface NPERootZone {
    zones: NPEZone[];
    proc: KERNEL_PROCESS;
    core: NPE_COORDINATES;
}

export interface NPERootZoneUXInfo extends NPERootZone {
    expandedState: boolean;
}

export interface NPEZone {
    id: string;
    zones: NPEZone[];
    start: number;
    end: number;
    depth: number;
}

export interface ZoneDrawingInfo {
    depth: number;
    start: number;
    end: number;
    id: string;
    color?: string;
}

export enum NPE_COORDINATE_INDEX {
    CHIP_ID,
    Y,
    X,
}

export enum NPE_LINK {
    CHIP_ID = NPE_COORDINATE_INDEX.CHIP_ID,
    Y = NPE_COORDINATE_INDEX.Y,
    X = NPE_COORDINATE_INDEX.X,
    NOC_ID,
    DEMAND,
    FABRIC_EVENT_SCOPE,
}

export interface NPEManifestEntry {
    global_call_count: number;
    file: string;
}

export enum KERNEL_PROCESS {
    BRISC = 'BRISC',
    TRISC_0 = 'TRISC_0',
    TRISC_1 = 'TRISC_1',
    NCRISC = 'NCRISC',
    ERISC = 'ERISC',
    CORE_AGG = 'CORE_AGG',
}

export const KERNEL_COLORS: Record<KERNEL_PROCESS, string> = {
    [KERNEL_PROCESS.BRISC]: `rgba(255, 99, 71, 1)`,
    [KERNEL_PROCESS.TRISC_0]: `rgba(34, 139, 34, 1)`,
    [KERNEL_PROCESS.TRISC_1]: `rgba(255, 215, 0, 1)`,
    [KERNEL_PROCESS.NCRISC]: `rgba(30, 144, 255, 1)`,
    [KERNEL_PROCESS.ERISC]: `rgba(186, 85, 211, 1)`,
    [KERNEL_PROCESS.CORE_AGG]: `rgba(255, 69, 0, 1)`,
};

export const getKernelColor = (proc: KERNEL_PROCESS): string => KERNEL_COLORS[proc] || 'rgba(255, 255,255, 1)';
