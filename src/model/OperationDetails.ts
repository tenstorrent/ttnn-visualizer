// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { PlotData } from 'plotly.js';
import { formatMemorySize, getCoresInRange, getMemoryAddress } from '../functions/math';
import {
    BufferData,
    Chunk,
    DeviceOperation,
    DeviceOperationNode,
    FragmentationEntry,
    Node,
    NodeType,
    OperationDetailsData,
    OperationRecord,
    Tensor,
} from './APIData';
import { BufferType } from './BufferType';
import { DRAM_MEMORY_SIZE } from '../definitions/DRAMMemorySize';
import { CONDENSED_PLOT_CHUNK_COLOR, PlotDataOverrides } from '../definitions/PlotConfigurations';
import { PlotDataCustom } from './PlotData';
import getChartData from '../functions/getChartData';
import { calculateCondensed } from '../functions/calculateCondensed';
import { L1_DEFAULT_MEMORY_SIZE } from '../definitions/L1MemorySize';
import { TensorDeallocationReport } from './BufferSummary';
import { BufferFootprint } from './MemoryAllocations';
import { normaliseDeviceId } from '../functions/cbDeviceSlots';
import { getBufferKey } from '../functions/summariseOperationBuffers';
import { getScopeOutcomes } from '../functions/scopeOutcomes';
import { getGraphNodeAddress } from '../functions/graphNodeParams';
import {
    getBufferFootprint,
    getL1BufferSizes,
    getL1SmallPerCoreSize,
    isL1BufferEventNode,
} from '../functions/bufferFootprints';

// Device-operation chunks come from graph nodes whose string `type` reads
// `'L1'` for L1 Small too. L1 and L1 Small are disjoint regions of one L1, so
// trying both can't hand a chunk another region's tensor.
const L1_REGIONS = [BufferType.L1, BufferType.L1_SMALL] as const;

/** What the model reads of each operation in the list: labels, and tensors to resolve buffer addresses. */
export type OperationDetailsListEntry = Pick<
    OperationRecord,
    'id' | 'name' | 'operationFileIdentifier' | 'inputs' | 'outputs'
>;

export interface OperationMemoryConfig {
    l1start: number;
    l1end: number;
    /** The bank count an interleaved L1 buffer spreads over, as `useGetL1BankCount` normalises it. */
    l1BankCount: number | null;
}

export interface OperationDetailsOptions {
    renderPattern: boolean;
    lateDeallocation: boolean;
    showHex: boolean;
}

export class OperationDetails implements Partial<OperationDetailsData> {
    id: number;

    inputs: Tensor[];

    outputs: Tensor[];

    buffers: BufferData[];

    deviceBuffers: BufferData[];

    l1_sizes: number[];

    stack_trace: string | null;

    tensorList: Tensor[];

    raw_device_operations: Node[] = [];

    device_operations: Node[] = [];

    // The per-core sizes Device operations and its plots draw `device_operations`' L1 buffers with.
    l1BufferFootprintByNodeId: Map<number, BufferFootprint> = new Map();

    // The per-core size each L1 Small buffer reserves, by address, as the L1 Small plot draws it. #2774
    l1SmallSizeByAddress: Map<number, number> = new Map();

    // Address-only view of `tensorsByBuffer` for callers that cannot say which
    // memory space they mean; L1 wins an address shared with another space.
    tensorListByAddress: Map<number, Tensor> = new Map();

    // Keyed by `getBufferKey`: DRAM and L1 are separate address spaces, so the
    // same address can hold a different tensor in each. #2078
    private tensorsByBuffer: Map<string, Tensor> = new Map();

    public tensorListById: Map<number, Tensor> = new Map();

    private operations: OperationDetailsListEntry[] = [];

    /**
     * Keyed by address because that is how buffers find their report. Built
     * from L1 buffers only (`useCreateTensorsByOperationByIdList`), so other
     * memory spaces must not consult it — an address there means something else.
     */
    private lateDeallocationByAddress: Map<number, TensorDeallocationReport> = new Map();

    public deviceOperations: DeviceOperation[] = [];

    private memoryConfig: OperationMemoryConfig;

    // TEMP (#1291): `${device_id}:${address}` -> real L1_Small Tensor sourced from
    // /api/tensors?buffer_type=3. Used by buildTensorMaps() until tt-metal
    // records producers/consumers for L1_Small and the standard backward op-walk
    // can locate them via op.inputs/op.outputs.
    // Composite key avoids cross-device collisions: the same L1_Small address can
    // exist on multiple devices in multi-chip reports, and would otherwise overwrite
    // each other in the map.
    private l1SmallTensorsByAddress: Map<string, Tensor> = new Map();

    private options: OperationDetailsOptions = {
        renderPattern: false,
        lateDeallocation: false,
        showHex: false,
    };

    protected static mergeDevices(operations: Node[]) {
        const multiDeviceOps: Node[] = [];
        const operationsByDevice: Map<string | number | undefined, Node[]> = new Map();
        let currentDeviceId: string | number | undefined;
        operations.forEach((op) => {
            if (op.node_type === NodeType.function_start) {
                const deviceId = Number(op.params.device_id);
                currentDeviceId = deviceId;
                if (op.params.device_id !== undefined) {
                    if (!operationsByDevice.has(deviceId)) {
                        operationsByDevice.set(deviceId, []);
                    }
                    operationsByDevice.get(deviceId)?.push(op);
                } else {
                    multiDeviceOps.push(op);
                }
            } else if (currentDeviceId !== undefined) {
                if (op.params.device_id === undefined) {
                    multiDeviceOps.push(op);
                } else {
                    operationsByDevice.get(currentDeviceId)?.push(op);
                }
            } else if (op.params.device_id !== undefined) {
                const deviceId = Number(op.params.device_id);

                if (!operationsByDevice.has(deviceId)) {
                    operationsByDevice.set(deviceId, []);
                }
                // PLO
                // galaxy
                // http://localhost:5173/operations/17
                // operationsByDevice.get(deviceId)?.push(op);
            } else {
                multiDeviceOps.push(op);
            }
        });

        const deviceIdList = [...operationsByDevice.keys()]
            .filter((el) => el !== undefined && el !== null)
            .map((el) => Number(el));

        const firstDevice = Math.min(...deviceIdList);

        const result: Node[] = [...multiDeviceOps, ...(operationsByDevice.get(firstDevice) || [])];
        result.sort((a, b) => a.id - b.id);
        return result;
    }

    constructor(
        data: OperationDetailsData,
        operations: OperationDetailsListEntry[],
        deallocationReport: TensorDeallocationReport[],
        memoryConfig: OperationMemoryConfig,
        options?: OperationDetailsOptions,
        // TEMP (#1291): pre-fetched L1_Small tensor list, supplied so the address->tensor
        // map can be populated with real tensor ids/shape/dtype while tt-metal does not yet
        // emit input_tensors/output_tensors rows for L1_Small allocations.
        l1SmallTensors: Tensor[] = [],
    ) {
        this.id = data.id;
        this.inputs = data.inputs;
        this.outputs = data.outputs;
        // yes, this is confusing. we have to retain this functionality
        this.buffers = data.buffersSummary;
        this.deviceBuffers = data.buffers;
        this.l1_sizes = data.l1_sizes;
        this.stack_trace = data.stack_trace;
        this.operations = operations;
        this.raw_device_operations = data.device_operations;
        this.lateDeallocationByAddress = new Map(deallocationReport.map((report) => [report.address, report]));
        // TODO: something in merge device ids is breaking the render. since we are not using device id atm its removed from the stack temporarily
        // this.device_operations = OperationDetails.mergeDevices(this.preprocessConnections(data.device_operations));
        this.device_operations = this.preprocessConnections(data.device_operations);
        this.options = options || { renderPattern: false, lateDeallocation: false, showHex: false };
        this.memoryConfig = memoryConfig;
        this.l1SmallTensorsByAddress = new Map(
            l1SmallTensors
                .filter(
                    (t): t is Tensor & { address: number; device_id: number } =>
                        t.address !== null && t.device_id !== null,
                )
                .map((t) => [`${t.device_id}:${t.address}`, t]),
        );

        this.inputs.forEach((tensor) => {
            tensor.producerNames = tensor.producers.map((op) => {
                return this.operations.find((operation) => operation.id === op)?.name || '';
            });
            tensor.consumerNames = tensor.consumers.map((op) => {
                return this.operations.find((operation) => operation.id === op)?.name || '';
            });
            tensor.operationIdentifier = tensor.producers
                .map((op) => {
                    return this.operations.find((operation) => operation.id === op)?.operationFileIdentifier || '';
                })
                .join('');
        });

        this.outputs.forEach((tensor: Tensor) => {
            tensor.producerNames = tensor.producers.map((op) => {
                return this.operations.find((operation) => operation.id === op)?.name || '';
            });
            tensor.consumerNames = tensor.consumers.map((op) => {
                return this.operations.find((operation) => operation.id === op)?.name || '';
            });
            tensor.operationIdentifier = this.operations.find(
                (operation) => operation.id === this.id,
            )?.operationFileIdentifier;
        });

        this.tensorList =
            [
                [
                    ...(this.inputs.map((input) => {
                        return { ...input, io: 'input' } as Tensor;
                    }) || []),
                ],
                [
                    ...(this.outputs.map((output) => {
                        return { ...output, io: 'output' } as Tensor;
                    }) || []),
                ],
            ].flat() || [];

        const { byBuffer, byAddress, byId } = this.buildTensorMaps();
        this.tensorsByBuffer = byBuffer;
        this.tensorListByAddress = byAddress;
        this.tensorsByBuffer.forEach((tensor) => {
            tensor.producerNames = tensor.producers.map((op) => {
                return this.operations.find((operation) => operation.id === op)?.name || '';
            });
            tensor.consumerNames = tensor.consumers.map((op) => {
                return this.operations.find((operation) => operation.id === op)?.name || '';
            });
        });
        this.tensorListById = byId;

        const deviceOpList: DeviceOperationNode[] = [];
        // By the start's id, not its name: a scope inside one of the same name would
        // otherwise take what its parent allocated after it closed. #2099
        const deviceOperationById = new Map<number, DeviceOperation>();
        if (this.device_operations !== null) {
            this.device_operations = this.sortDeviceOperationsByBufferDeallocation(this.device_operations);
            const { footprintByNodeId, l1SmallSizeByAddress } = getL1BufferSizes(
                this.device_operations,
                this.deviceBuffers ?? [],
                memoryConfig.l1BankCount,
            );
            this.l1BufferFootprintByNodeId = footprintByNodeId;
            this.l1SmallSizeByAddress = l1SmallSizeByAddress;
            const { closesByIndex } = getScopeOutcomes(this.device_operations, false);

            this.device_operations.forEach((node, index) => {
                closesByIndex.get(index)?.forEach(() => deviceOpList.pop());

                if (node.node_type === NodeType.function_start) {
                    const deviceOperation: DeviceOperation = {
                        name: node.params.name,
                        cbList: [],
                        bufferList: [],
                        deallocateCBs: false,
                        deallocateBuffers: false,
                        tensor: undefined,
                        events: [],
                        id: node.id,
                    };
                    this.deviceOperations.push(deviceOperation);
                    deviceOperationById.set(node.id, deviceOperation);
                    deviceOpList.push(node);
                }
                if (node.node_type === NodeType.circular_buffer_allocate) {
                    const deviceOpNode = deviceOpList.at(-1);
                    if (deviceOpNode) {
                        const deviceOp = deviceOperationById.get(deviceOpNode.id);

                        if (deviceOp) {
                            // Accept string/number for forward-compat — keep in sync with processMemoryAllocations. #1651 / #1652
                            const rawGlobalFlag = node.params.globally_allocated as unknown;
                            const globallyAllocated = rawGlobalFlag === '1' || rawGlobalFlag === 1;
                            deviceOp.cbList.push({
                                address: getGraphNodeAddress(node.params) ?? NaN,
                                size: parseInt(node.params.size, 10),
                                core_range_set: node.params.core_range_set,
                                num_cores: getCoresInRange(node.params.core_range_set),
                                colorVariance: deviceOp.id,
                                globallyAllocated,
                                // Normalised here rather than read as a number: absent in
                                // older captures and emitted as a string by at least one
                                // other. Without it every device's copy of a CB became its
                                // own legend row. #1844 / #1879
                                device_id: normaliseDeviceId(node.params.device_id),
                            });
                        }
                    }
                }

                if (node.node_type === NodeType.circular_buffer_deallocate_all) {
                    // noop
                }
                if (node.node_type === NodeType.buffer_allocate) {
                    const deviceOpNode = deviceOpList.at(-1);
                    if (deviceOpNode) {
                        const deviceOp = deviceOperationById.get(deviceOpNode.id);

                        if (deviceOp) {
                            if (isL1BufferEventNode(node)) {
                                deviceOp.bufferList.push({
                                    address: getGraphNodeAddress(node.params) ?? NaN,
                                    size: getBufferFootprint(node, this.l1BufferFootprintByNodeId).perCoreSize,
                                    layout: node.params.layout,
                                    type: node.params.type,
                                });
                            }
                        }
                    }
                }
                if (node.node_type === NodeType.tensor) {
                    const deviceOpNode = deviceOpList.at(-1);
                    if (deviceOpNode) {
                        const deviceOp = deviceOperationById.get(deviceOpNode.id);

                        if (deviceOp) {
                            deviceOp.tensor = { shape: node.params.shape, id: node.params.tensor_id };
                        }
                    }
                }

                if (node.node_type === NodeType.buffer_deallocate) {
                    // noop
                }
            });
        }

        this.getGroupedMemoryReport = this.getGroupedMemoryReport.bind(this);
    }

    // `bufferTypes` is required so every call states its memory space: an untyped
    // fallback would hand a bar with no tensor of its own the tensor another
    // space keeps at the same address. Types are tried in order. #2078
    private getChartData(
        memory: Chunk[],
        bufferTypes: readonly BufferType[],
        overrides?: PlotDataOverrides,
    ): Partial<PlotData>[] {
        return getChartData(
            memory,
            (address) => {
                for (const bufferType of bufferTypes) {
                    const tensor = this.getTensorForBuffer(address, bufferType);

                    if (tensor) {
                        return tensor;
                    }
                }

                return null;
            },
            overrides,
            this.options,
        );
    }

    get memorySizeL1(): number {
        // TODO: memorysize will need to be read from the appropriate device even though its likely going to be the same for the multichip scenario
        return this.l1_sizes?.[0] || L1_DEFAULT_MEMORY_SIZE;
    }

    /** The L1 tensor at `address` still held past its last use, if any. */
    getLateDeallocationForAddress(address: number): TensorDeallocationReport | null {
        return this.lateDeallocationByAddress.get(address) ?? null;
    }

    /** Tensors held past their last use at this operation, counted once each. */
    get lateDeallocationCount(): number {
        return new Set([...this.lateDeallocationByAddress.values()].map((report) => report.id)).size;
    }

    getTensorForAddress(address: number): Tensor | null {
        return this.tensorListByAddress.get(address) || null;
    }

    getTensorForBuffer(address: number, bufferType: BufferType): Tensor | null {
        return this.tensorsByBuffer.get(getBufferKey(bufferType, address)) ?? null;
    }

    /**
     * The tensor for a graph node, within its memory space (see `getNodeBufferType`).
     * A node with none falls back to the address-only lookup, where L1 wins. #2078
     */
    getTensorForNode(address: number, bufferType: BufferType | undefined): Tensor | null {
        return bufferType !== undefined
            ? this.getTensorForBuffer(address, bufferType)
            : this.getTensorForAddress(address);
    }

    getTensorProducerConsumer(id: number | null) {
        if (id === null) {
            return { producers: [], consumers: [] };
        }

        let tensor: Tensor | undefined = this.tensorList.find((t) => t.id === id);

        if (!tensor) {
            tensor = this.tensorListById.get(id);
            if (!tensor) {
                return { producers: [], consumers: [] };
            }
        }

        return {
            producers: tensor.producers.map((op, index) => ({
                id: op,
                name: tensor?.producerNames[index],
            })),
            consumers: tensor.consumers.map((op, index) => ({
                id: op,
                name: tensor?.consumerNames[index],
            })),
        };
    }

    getGroupedMemoryReport(bufferType: BufferType) {
        const groupedMap = new Map<number, FragmentationEntry[]>();

        this.deviceBuffers
            .filter((buffer) => buffer.buffer_type === bufferType)
            .forEach((buffer) => {
                const entry: FragmentationEntry = {
                    ...buffer,
                    size: buffer.max_size_per_bank,
                    tensorId: this.getTensorForBuffer(buffer.address, bufferType)?.id,
                };

                if (groupedMap.has(entry.address)) {
                    groupedMap.get(entry.address)?.push(entry);
                } else {
                    groupedMap.set(entry.address, [entry]);
                }
            });

        return groupedMap;
    }

    memoryData(bufferType: BufferType = BufferType.L1): {
        chartData: Partial<PlotDataCustom>[];
        memory: Chunk[];
        fragmentation: FragmentationEntry[];
        condensed: Chunk;
        condensedChart: Partial<PlotData>[];
        cbChartData: Partial<PlotData>[];
        cbChartDataByOperation: Map<{ name: string; index: number }, Partial<PlotData>[]>;
        cbMemory: Chunk[];
        bufferChartData: Partial<PlotData>[];
        bufferChartDataByOperation: Map<{ name: string; index: number }, Partial<PlotData>[]>;
        bufferMemory: Chunk[];
    } {
        const fragmentation: FragmentationEntry[] = [];
        const memory: Chunk[] =
            this.buffers
                ?.filter((buffer: BufferData) => buffer.buffer_type === bufferType)
                .map((buffer: BufferData) => {
                    // The report only describes L1: an address match in DRAM or
                    // L1 Small is a coincidence, not a finding.
                    const lateDeallocation =
                        bufferType === BufferType.L1 && this.lateDeallocationByAddress.has(buffer.address);

                    // L1 Small takes the size the allocation reserved, padded to the L1 alignment (#2774). L1 rows
                    // keep the snapshot's, which is what the L1 Memory legend has always read.
                    const size =
                        bufferType === BufferType.L1_SMALL
                            ? (this.l1SmallSizeByAddress.get(buffer.address) ??
                              getL1SmallPerCoreSize(buffer.max_size_per_bank, null))
                            : buffer.max_size_per_bank;

                    return {
                        address: buffer.address,
                        size,
                        tensorId: this.getTensorForBuffer(buffer.address, bufferType)?.id,
                        lateDeallocation,
                    };
                })
                .sort((a, b) => a.address - b.address) || [];

        const cbMemory = bufferType === BufferType.L1 ? this.deviceOperations.flatMap((op) => op.cbList) : [];
        // Aliased CBs share bytes with a tensor already in `memory` — exclude them to avoid double-counting. #1652
        const anonymousCBMemory = cbMemory.filter((cb) => !cb.globallyAllocated);
        const bufferMemory =
            bufferType === BufferType.L1
                ? this.deviceOperations.flatMap((op) => op.bufferList).filter((op) => op.type === 'L1')
                : [];

        const totalMemory = [
            { address: 0, size: 0 },
            ...cbMemory,
            ...memory,
            ...bufferMemory,
            {
                address: this.memorySizeL1,
                size: 0,
            },
        ].sort((a, b) => a.address - b.address);

        const continuousMemory: Chunk[] = [];
        totalMemory.forEach((chunk) => {
            if (continuousMemory.length === 0) {
                continuousMemory.push({ ...chunk });
            } else {
                const lastChunk = continuousMemory[continuousMemory.length - 1];
                if (lastChunk.address + lastChunk.size >= chunk.address) {
                    lastChunk.size = Math.max(lastChunk.size, chunk.address + chunk.size - lastChunk.address);
                } else {
                    continuousMemory.push({ ...chunk });
                }
            }
        });

        if (bufferType === BufferType.L1) {
            continuousMemory.forEach((chunk, index) => {
                if (index > 0) {
                    let prevChunkIndex = index - 1;
                    let prevChunk = continuousMemory[prevChunkIndex];
                    while (prevChunkIndex >= 0 && prevChunk.address + prevChunk.size > chunk.address) {
                        prevChunkIndex--;
                        if (prevChunkIndex >= 0) {
                            prevChunk = continuousMemory[prevChunkIndex];
                        }
                    }
                    if (prevChunkIndex >= 0 && prevChunk.address + prevChunk.size < chunk.address) {
                        if (
                            prevChunk.address + prevChunk.size > this.memoryConfig.l1start &&
                            prevChunk.address < this.memoryConfig.l1end
                        ) {
                            fragmentation.push({
                                address: prevChunk.address + prevChunk.size,
                                size: chunk.address - (prevChunk.address + prevChunk.size),
                                empty: true,
                            });
                        } else if (prevChunk.address === 0 && prevChunk.size === 0) {
                            const address = this.memoryConfig.l1start ?? 0;
                            const size = chunk.address - address;
                            if (size > 0) {
                                fragmentation.push({
                                    address,
                                    size,
                                    empty: true,
                                });
                            }
                        }
                    }
                }
            });
        }
        const largestEmpty = fragmentation.length
            ? fragmentation.reduce((prev, current) => {
                  return prev.size > current.size ? prev : current;
              })
            : { size: 0 };

        fragmentation.forEach((fragment) => {
            if (fragment.size === largestEmpty.size) {
                fragment.largestEmpty = true;
            }
        });

        const condensed: Chunk = calculateCondensed(memory);
        const cbCondensed: Chunk = calculateCondensed(anonymousCBMemory);
        const bufferCondensed: Chunk = calculateCondensed(bufferMemory);

        const chartData = this.getChartData(memory, [bufferType]);
        const cbColor = '#e2defc';
        const cbHoverTemplate = `
<span style="color:${cbColor};font-size:20px;">&#9632;</span>
${getMemoryAddress(cbCondensed.address, this.options.showHex)} <br />${formatMemorySize(cbCondensed.size, 2)}
<br><br>CBs Summary
<extra></extra>`;

        const cbChartData = this.getChartData([cbCondensed], [BufferType.L1], {
            color: cbColor,
            hovertemplate: cbHoverTemplate,
        });
        const cbChartDataByOperation: Map<{ name: string; index: number }, Partial<PlotData>[]> = new Map();
        this.deviceOperations.forEach((op) => {
            if (op.cbList.length !== 0) {
                // Aliased CBs are emitted as a separate outlined trace so they don't obscure the tensor below. #1652
                const anonymousCBs = op.cbList.filter((cb) => !cb.globallyAllocated);
                const aliasedCBs = op.cbList.filter((cb) => cb.globallyAllocated);
                const filled = this.getChartData(anonymousCBs, L1_REGIONS, { colorVariance: op.id });
                const outlined =
                    aliasedCBs.length > 0
                        ? this.getChartData(aliasedCBs, L1_REGIONS, { colorVariance: op.id, outline: true })
                        : [];
                cbChartDataByOperation.set(
                    {
                        name: op.name,
                        index: op.id,
                    },
                    [...filled, ...outlined],
                );
            }
        });

        const bufferColor = '#fcdefa';
        const bufferHoverTemplate = `
<span style="color:${bufferColor};font-size:20px;">&#9632;</span>
${getMemoryAddress(bufferCondensed.address, this.options.showHex)} <br /> ${formatMemorySize(bufferCondensed.size, 2)}
<br><br>Buffers Summary
<extra></extra>`;
        const bufferChartData = this.getChartData([bufferCondensed], [BufferType.L1], {
            color: bufferColor,
            hovertemplate: bufferHoverTemplate,
        });
        const bufferChartDataByOperation: Map<{ name: string; index: number }, Partial<PlotData>[]> = new Map();
        this.deviceOperations.forEach((op) => {
            if (op.bufferList.length !== 0 && op.bufferList[0].type === 'L1') {
                bufferChartDataByOperation.set(
                    {
                        name: op.name,
                        index: op.id,
                    },
                    this.getChartData(op.bufferList, L1_REGIONS),
                );
            }
        });

        const condensedChart = this.getChartData([condensed], [bufferType]);

        if (condensedChart[0] !== undefined && bufferType === BufferType.L1_SMALL) {
            condensedChart[0].marker!.color = CONDENSED_PLOT_CHUNK_COLOR;
            condensedChart[0].hovertemplate = `
    <span style="color:${CONDENSED_PLOT_CHUNK_COLOR};font-size:20px;">&#9632;</span>
<br />
<span>L1 Small Condensed view</span>
<extra></extra>`;
        }

        return {
            chartData,
            memory,
            fragmentation,
            condensed,
            condensedChart,
            cbChartData,
            cbChartDataByOperation,
            cbMemory,
            bufferChartData,
            bufferChartDataByOperation,
            bufferMemory,
        };
    }

    /** DRAM only: its chunks resolve DRAM tensors, and `max` falls back to DRAM's size. */
    public getDramMemoryDelta(delta1: Chunk[], delta2: Chunk[]) {
        const delta = delta1.length > 0 ? delta1 : delta2;

        return {
            chartData: this.getChartData(delta, [BufferType.DRAM]),
            // eslint-disable-next-line no-unsafe-optional-chaining
            min: delta[0]?.address - 10240 || 0,
            // eslint-disable-next-line no-unsafe-optional-chaining
            max: delta[delta.length - 1]?.address + delta[delta.length - 1]?.size + 10240 || DRAM_MEMORY_SIZE,
            memory: delta,
        };
    }

    private buildTensorMaps(): {
        byBuffer: Map<string, Tensor>;
        byAddress: Map<number, Tensor>;
        byId: Map<number, Tensor>;
    } {
        const byBuffer: Map<string, Tensor> = new Map();
        const byAddress: Map<number, Tensor> = new Map();
        const byId: Map<number, Tensor> = new Map();

        // L1 wins a shared key in the untyped maps. A tensor with no recorded
        // type matches every buffer at its address, so `byId` can see one id twice.
        const record = (bufferType: BufferType, address: number, tensor: Tensor) => {
            const stamped: Tensor = { ...tensor, buffer_type: bufferType };

            byBuffer.set(getBufferKey(bufferType, address), stamped);

            if (!byAddress.has(address) || bufferType === BufferType.L1) {
                byAddress.set(address, stamped);
            }

            if (!byId.has(stamped.id) || bufferType === BufferType.L1) {
                byId.set(stamped.id, stamped);
            }
        };

        const currentOperation = this.operations.find((op) => op.id === this.id);

        for (const buffer of this.buffers) {
            const bufferAddress = buffer.address;
            const bufferType = buffer.buffer_type;
            // A tensor in another memory space at the same address is a different
            // tensor. Older reports may leave the type unset; those still match.
            const isBufferTensor = (candidate: Tensor) =>
                candidate.address === bufferAddress &&
                (candidate.buffer_type == null || candidate.buffer_type === bufferType);
            let tensor: Tensor | undefined;

            for (let i = this.operations.indexOf(currentOperation!); i >= 0; i--) {
                const op = this.operations[i];
                tensor = op.outputs.find(isBufferTensor);

                if (tensor !== undefined) {
                    break;
                }

                tensor = op.inputs.find(isBufferTensor);

                if (tensor !== undefined) {
                    break;
                }
            }

            if (tensor !== undefined) {
                record(bufferType, bufferAddress, tensor);
            } else if (bufferType === BufferType.L1_SMALL) {
                // TEMP (#1291): L1_Small tensors are not yet reported with
                // producers/consumers from tt-metal, so they never match the
                // backward op-walk above. Look them up by address in the
                // pre-fetched L1_Small tensor list (/api/tensors?buffer_type=3).
                // Remove this entire branch once tt-metal emits proper
                // input_tensors/output_tensors rows for L1_Small (see tt-metal
                // graph_processor.cpp::track_allocate).
                const l1SmallTensor = this.l1SmallTensorsByAddress.get(`${buffer.device_id}:${bufferAddress}`);
                if (l1SmallTensor !== undefined) {
                    record(bufferType, bufferAddress, l1SmallTensor);
                }
            }
        }

        return { byBuffer, byAddress, byId };
    }

    // eslint-disable-next-line class-methods-use-this
    private preprocessConnections(ops: Node[]) {
        if (!Array.isArray(ops)) {
            return [];
        }
        const captureStart = ops.find((op) => op.node_type === NodeType.capture_start);
        const operations: Node[] = ops.map((op) => ({ ...op, inputs: [], outputs: [] }));
        const getConnectedNodes = (node: Node): Node[] => {
            return node.connections
                .map((connection) => {
                    return operations.find((connectedNode) => connectedNode.id === connection);
                })
                .filter((n) => n) as Node[];
        };
        operations.forEach((op) => {
            if (op.node_type === NodeType.function_start) {
                // outputs
                op.outputs = getConnectedNodes(op).flatMap((node) => {
                    if (node?.node_type === NodeType.function_end) {
                        return getConnectedNodes(node).filter(
                            (out) =>
                                out?.node_type !== NodeType.capture_end && out?.node_type !== NodeType.function_start,
                        );
                    }
                    return [];
                });

                // An end takes its start's device, which `processMemoryAllocations` reads.
                getConnectedNodes(op).forEach((n) => {
                    if (n.node_type === NodeType.function_end) {
                        n.params.device_id = op.params.device_id;
                    }
                });
            } else if (op.node_type === NodeType.buffer) {
                const connectedNodes = getConnectedNodes(op);
                connectedNodes.forEach((n) => {
                    if (n.node_type === NodeType.tensor) {
                        n.params.device_id = op.params.device_id;
                        if (!n.buffer) {
                            n.buffer = [];
                        }
                        const deviceId = (op.params.device_id as number) || 0;
                        n.buffer[deviceId] = op;
                    }
                });
            } else if (op.node_type === NodeType.buffer_allocate) {
                const connectedNodes = getConnectedNodes(op);
                connectedNodes.forEach((n: Node) => {
                    if (n.node_type === NodeType.buffer) {
                        const deviceId = (op.params.device_id as number) || 0;
                        const bufferDeviceId = (n.params.device_id as number) || 0;
                        if (deviceId === bufferDeviceId) {
                            n.allocation = op;
                        }
                        // n.params.device_id = op.params.device_id;
                        // if (!n.allocation) {
                        //     n.allocation = [];
                        // }
                        // n.allocation.push(op);
                    }
                });
            } else if (op.node_type === NodeType.circular_buffer_allocate) {
                const numCores = getCoresInRange(op.params.core_range_set);
                op.params.num_cores = numCores.toString();
            } else if (op.node_type !== NodeType.function_end && op.node_type !== NodeType.capture_start) {
                // inputs reversed
                const connectedNodes = getConnectedNodes(op);
                connectedNodes.forEach((n) => {
                    if (n.node_type === NodeType.function_start) {
                        n.inputs.push(op);
                    }
                });
            }
        });
        operations
            .filter((op) => op.node_type === NodeType.function_start)
            .filter((op) => !captureStart?.connections.includes(op.id))
            .forEach((op) => {
                op.outputs.forEach((n) => {
                    if (n.node_type === NodeType.tensor) {
                        if (n.params.device_id !== undefined) {
                            // KEEPING in case device id arrays confirmed
                            // op.params.derivedDeviceId = [
                            //     ...new Set(op.params.derivedDeviceId || [n.params.device_id]),
                            // ];
                            // op.params.device_id = n.params.device_id;
                        }
                    }
                });
            });
        return operations;
    }

    // Mirrored in `backend/ttnn_visualizer/agent/circular_buffers.py` (`sort_by_buffer_deallocation`). #2218
    // Scopes close where `getScopeOutcomes` closes them, in each pass's own array. #2099
    // eslint-disable-next-line class-methods-use-this
    sortDeviceOperationsByBufferDeallocation(deviceOperations: Node[]): Node[] {
        const circularBufferDeallocations: Map<number, Node> = new Map();
        const nodes: Node[] = [];
        const opList: Node[] = [];
        const rawOutcomes = getScopeOutcomes(deviceOperations, false);

        deviceOperations.forEach((node, index) => {
            rawOutcomes.closesByIndex.get(index)?.forEach(() => opList.pop());
            if (node.node_type === NodeType.function_start) {
                opList.push(node);
            }
            if (node.node_type === NodeType.circular_buffer_deallocate_all) {
                const opId = opList.length > 0 ? opList[opList.length - 1].id : -1;
                circularBufferDeallocations.set(opId, node);
            } else {
                nodes.push(node);
            }
        });
        rawOutcomes.closesAtEnd.forEach(() => opList.pop());

        // Dropping the free-alls leaves the starts and ends as they were but moves
        // their indices, so this pass takes its own.
        const keptOutcomes = getScopeOutcomes(nodes, false);
        const sortedNodes: Node[] = [];
        nodes.forEach((node, index) => {
            sortedNodes.push(node);
            keptOutcomes.closesByIndex.get(index)?.forEach(() => opList.pop());
            if (node.node_type === NodeType.function_start) {
                opList.push(node);
            }
            if (node.node_type === NodeType.circular_buffer_allocate) {
                const nextNode = nodes[index + 1];
                const matchingDeallocate = circularBufferDeallocations.get(
                    opList.length > 0 ? opList[opList.length - 1].id : -1,
                );
                if (matchingDeallocate && nextNode && nextNode.node_type !== NodeType.circular_buffer_allocate) {
                    sortedNodes.push(matchingDeallocate);
                }
            }
        });
        return sortedNodes;
    }
}
