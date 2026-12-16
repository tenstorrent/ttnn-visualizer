// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Device operation arguments as captures print them. The sharded configs are verbatim from a
// January 2026 capture, including the printer's habit of leaving each `shard_spec` core range
// one `}` short (`nd_shard_spec` is well-formed JSON); the interleaved ones and the params are verbatim from an August 2026
// capture, which appends `per_core_allocation`.

export const HEIGHT_SHARDED_L1 =
    'MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,buffer_type=BufferType::L1,shard_spec=ShardSpec{grid=[{"start":{"x":0,"y":0},"end":{"x":3,"y":0}], shape=[32, 32], orientation=ShardOrientation::ROW_MAJOR},nd_shard_spec={"shard_shape":[32, 32],"grid":[{"start":{"x":0,"y":0},"end":{"x":3,"y":0}}],"orientation":"ShardOrientation::ROW_MAJOR","shard_distribution_strategy":"ShardDistributionStrategy::ROUND_ROBIN_1D"},created_with_nd_shard_spec=0)';

export const WIDTH_SHARDED_L1_TWO_RANGES =
    'MemoryConfig(memory_layout=TensorMemoryLayout::WIDTH_SHARDED,buffer_type=BufferType::L1,shard_spec=ShardSpec{grid=[{"start":{"x":0,"y":0},"end":{"x":7,"y":6}, {"start":{"x":0,"y":7},"end":{"x":5,"y":7}], shape=[32, 384], orientation=ShardOrientation::ROW_MAJOR},nd_shard_spec={"shard_shape":[32, 384],"grid":[{"start":{"x":0,"y":0},"end":{"x":7,"y":6}}, {"start":{"x":0,"y":7},"end":{"x":5,"y":7}}],"orientation":"ShardOrientation::ROW_MAJOR","shard_distribution_strategy":"ShardDistributionStrategy::ROUND_ROBIN_1D"},created_with_nd_shard_spec=0)';

// Verbatim from an older capture, whose printer wrote `ShardSpec(...)` and `NdShardSpec(...)`
// with `(x=..,y=..)` grids and no distribution strategy.
export const OLDER_HEIGHT_SHARDED_L1 =
    'MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,buffer_type=BufferType::L1,shard_spec=ShardSpec(grid={[(x=0,y=0) - (x=7,y=7)]},shape={1600, 96},orientation=ShardOrientation::ROW_MAJOR,mode=ShardMode::PHYSICAL,physical_shard_shape=std::nullopt),nd_shard_spec=NdShardSpec(shard_shape=Shape([1600, 96]),grid={[(x=0,y=0) - (x=7,y=7)]},orientation=ShardOrientation::ROW_MAJOR),created_with_nd_shard_spec=0)';

// No printer writes a brace inside a grid; the backend reads this as no shard spec.
export const OLDER_GRID_HOLDING_A_BRACE =
    'MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,buffer_type=BufferType::L1,shard_spec=ShardSpec(grid={[(x=0,y=0){]},shape={32, 64},orientation=ShardOrientation::ROW_MAJOR))';

export const INTERLEAVED_DRAM =
    'MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,buffer_type=BufferType::DRAM,shard_spec=std::nullopt,nd_shard_spec=std::nullopt,created_with_nd_shard_spec=0,per_core_allocation=0)';

export const INTERLEAVED_L1 =
    'MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,buffer_type=BufferType::L1,shard_spec=std::nullopt,nd_shard_spec=std::nullopt,created_with_nd_shard_spec=0,per_core_allocation=0)';

export const makeDeviceTensor = (
    memoryConfig: string,
    shape = '[1, 1, 128, 32]',
    dtype = 'BFLOAT16',
    storage = 'DeviceStorage()',
) =>
    `Tensor(storage=${storage},tensor_spec=TensorSpec(logical_shape=Shape(${shape}),tensor_layout=TensorLayout(dtype=DataType::${dtype},page_config=PageConfig(config=TilePageConfig(tile=Tile(tile_shape={32, 32},face_shape={16, 16},num_faces=4))),memory_config=${memoryConfig},alignment=Alignment([32, 32]))))`;

export const MATMUL_PARAMS = `MatmulParams(<variant>, 1, ${INTERLEAVED_L1}, DataType::BFLOAT16, ComputeKernelConfig(math_fidelity=HiFi4,math_approx_mode=0,fp32_dest_acc_en=1,packer_l1_acc=0,dst_full_sync_en=0,throttle_level=ThrottleLevel::NO_THROTTLE), 0, std::nullopt, std::nullopt, 0, 0, 0, Tile(tile_shape={32, 32},face_shape={16, 16},num_faces=4), std::nullopt, std::nullopt)`;

// An interleaved tensor first, so a parser that reads across tensors gives it the second's shard spec.
export const MIXED_TENSOR_TUPLE = `{${makeDeviceTensor(INTERLEAVED_DRAM, '[3200, 1792]')}, ${makeDeviceTensor(HEIGHT_SHARDED_L1)}}`;

export const UNPARSED_ARGUMENTS: [string, string][] = [
    ['an opaque params struct', '<AllGatherAsyncParams>'],
    ['nullopt', 'nullopt'],
    ['a bare shape', 'Shape([1, 8])'],
    [
        'an older unsupported type',
        '[ unsupported type , std::reference_wrapper<ttnn::operations::matmul::operation_attributes_t const>]',
    ],
];
