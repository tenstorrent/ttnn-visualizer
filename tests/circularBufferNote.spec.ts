// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getCircularBufferNote } from '../src/functions/circularBufferNote';
import { Node, NodeType } from '../src/model/APIData';
import { StringBufferType } from '../src/model/BufferType';

// Written out rather than imported, so that a state given another state's sentence fails too.
const NO_GRAPH = 'This report has no captured graph for this operation, so its use of circular buffers is unknown.';
const NOTHING_LAUNCHED = 'This operation ran no program on the device, so it has no circular buffers to show.';
const LAUNCH_FAILED = "This operation's launch failed, and tt-metal recorded no circular buffers for it.";
const CACHED = "This operation ran from the program cache, so tt-metal didn't record any circular buffers it may use.";
const LIKELY_CACHED =
    'tt-metal recorded no circular buffers for this operation, most likely because it ran from the program cache.';
const CAUSE_UNKNOWN = 'tt-metal recorded no circular buffers for this operation, so its use of them is unknown.';

const CACHE_HIT = { program_cache_hit: true };
const CACHE_MISS = { program_cache_hit: false };
const NO_FLAG = {};

const buildNode = (nodeType: NodeType, params: object = {}): Node =>
    ({ node_type: nodeType, params }) as unknown as Node;

const CIRCULAR_BUFFER = buildNode(NodeType.circular_buffer_allocate);
// tt-metal records one on every launch, and one when it destroys a program.
const FREE_ALL = buildNode(NodeType.circular_buffer_deallocate_all);
// Before a launch's free-all this is an output tensor; after it, a new program's kernels.
const DRAM_BUFFER = buildNode(NodeType.buffer_allocate, { type: StringBufferType.DRAM });
const L1_BUFFER = buildNode(NodeType.buffer_allocate, { type: StringBufferType.L1 });

const openScope = (name: string, params: object = NO_FLAG): Node =>
    buildNode(NodeType.function_start, { name, ...params });

const closeScope = (name: string): Node => buildNode(NodeType.function_end, { name });

const buildScope = (name: string, params: object, ...inner: Node[]): Node[] => [
    openScope(name, params),
    ...inner,
    closeScope(name),
];

const buildFailedScope = (name: string, ...inner: Node[]): Node[] => [
    openScope(name),
    ...inner,
    buildNode(NodeType.function_end, { name, aborted: 'true' }),
];

const OUTPUT_TENSOR = buildScope('tt::tt_metal::create_device_tensor', NO_FLAG, DRAM_BUFFER);

const getNote = (nodes: Node[], hasRecordedError = false): string | null =>
    getCircularBufferNote(
        [buildNode(NodeType.capture_start), ...nodes, buildNode(NodeType.capture_end)],
        hasRecordedError,
    );

describe('getCircularBufferNote', () => {
    // The backend serves whatever JSON the report stored.
    it.each<[string, unknown]>([
        ['missing', null],
        ['empty', []],
        ['a string', 'captured graph unavailable'],
        ['an object with a length', { length: 2 }],
    ])('says the report has no captured graph when the stored one is %s', (_graph, nodes) => {
        expect(getCircularBufferNote(nodes as Node[], false)).toBe(NO_GRAPH);
    });

    it.each<[string, Node[]]>([
        ['only its capture markers', []],
        ['only host scopes', buildScope('Tensor::to_device', NO_FLAG, DRAM_BUFFER)],
        // tt-metal records the operation but skips the launch when the tensor is empty.
        ['a device operation that skipped its launch', buildScope('UnaryDeviceOperation', NO_FLAG)],
        ['a program destroyed in a host scope', buildScope('Tensor::deallocate', NO_FLAG, FREE_ALL)],
        ['a program destroyed outside every scope', [FREE_ALL]],
    ])('says nothing ran on the device when the graph holds %s', (_contents, nodes) => {
        expect(getNote(nodes)).toBe(NOTHING_LAUNCHED);
    });

    it('says a launch ran from the program cache when its flag says so', () => {
        expect(getNote(buildScope('HaloDeviceOperation', CACHE_HIT, ...OUTPUT_TENSOR, FREE_ALL))).toBe(CACHED);
    });

    it('gives no cause when the flag says the program was built here', () => {
        const nodes = buildScope('PadDeviceOperation', CACHE_MISS, ...OUTPUT_TENSOR, FREE_ALL, DRAM_BUFFER);

        expect(getNote(nodes)).toBe(CAUSE_UNKNOWN);
    });

    it.each<[string, Node[], string | null]>([
        ['was cached', buildScope('HaloDeviceOperation', CACHE_HIT, FREE_ALL), CACHED],
        [
            'recorded its circular buffers',
            buildScope('HaloDeviceOperation', CACHE_MISS, FREE_ALL, CIRCULAR_BUFFER, DRAM_BUFFER),
            null,
        ],
    ])('does not take a destroyed program for a launch when the flagged launch %s', (_state, flagged, note) => {
        const destroyed = buildScope('UnaryDeviceOperation', NO_FLAG, FREE_ALL);

        expect(getNote([...flagged, ...destroyed])).toBe(note);
    });

    describe('in an older report, where no launch has the flag', () => {
        it.each<[string, Node[]]>([
            ['in a scope of its own', OUTPUT_TENSOR],
            ["in the launch's own scope", [DRAM_BUFFER]],
        ])('says a launch was most likely cached when only its output went to DRAM, %s', (_where, output) => {
            expect(getNote(buildScope('Untilize', NO_FLAG, ...output, FREE_ALL))).toBe(LIKELY_CACHED);
        });

        it('gives no cause for a launch that wrote its kernels to DRAM, which a cached one does not', () => {
            const nodes = buildScope('MoveDeviceOperation', NO_FLAG, ...OUTPUT_TENSOR, FREE_ALL, DRAM_BUFFER);

            expect(getNote(nodes)).toBe(CAUSE_UNKNOWN);
        });

        it('says a launch was most likely cached when all it allocated afterwards went to L1', () => {
            expect(getNote(buildScope('Untilize', NO_FLAG, FREE_ALL, L1_BUFFER))).toBe(LIKELY_CACHED);
        });

        it('counts the launches it covers, and not the scopes around them', () => {
            const nodes = buildScope(
                'ttnn::conv2d',
                NO_FLAG,
                ...buildScope('HaloDeviceOperation', NO_FLAG, FREE_ALL, CIRCULAR_BUFFER, CIRCULAR_BUFFER, DRAM_BUFFER),
                ...buildScope('MoveDeviceOperation', NO_FLAG, FREE_ALL, DRAM_BUFFER),
                ...buildScope('Conv2dDeviceOperation', NO_FLAG, FREE_ALL),
            );

            expect(getNote(nodes)).toBe(
                "tt-metal recorded circular buffers for only 1 of this operation's 3 device operations.",
            );
        });
    });

    it.each<[string, Node[], boolean]>([
        ['ended aborted', buildFailedScope('GenericOpDeviceOperation', FREE_ALL), false],
        // A launch that fails validation throws before its free-all.
        ['ended aborted with nothing in it', buildFailedScope('GenericOpDeviceOperation'), false],
        // Older tt-metal versions leave a failed launch's scope open.
        ['never ended and the operation has an error', [openScope('GenericOpDeviceOperation'), FREE_ALL], true],
    ])('says the launch failed when its scope %s', (_ending, nodes, hasRecordedError) => {
        expect(getNote(nodes, hasRecordedError)).toBe(LAUNCH_FAILED);
    });

    // Older tt-metal leaves a failed launch's scope open, so another scope's start or end has to close it. Only then
    // does the circular buffer recorded last belong to the outer launch.
    it.each<[string, Node[], string]>([
        [
            'the next one at its level starts',
            [
                { ...openScope('UpsampleOperation'), stacking_level: 1 },
                { ...openScope('HaloDeviceOperation'), stacking_level: 2 },
                { ...openScope('MoveDeviceOperation'), stacking_level: 2 },
                CIRCULAR_BUFFER,
                closeScope('MoveDeviceOperation'),
                CIRCULAR_BUFFER,
                closeScope('UpsampleOperation'),
            ],
            "tt-metal recorded circular buffers for only 2 of this operation's 3 device operations.",
        ],
        [
            'the one around it ends',
            [
                openScope('UpsampleOperation'),
                openScope('MoveDeviceOperation'),
                FREE_ALL,
                openScope('HaloDeviceOperation'),
                closeScope('MoveDeviceOperation'),
                CIRCULAR_BUFFER,
                closeScope('UpsampleOperation'),
            ],
            "tt-metal recorded circular buffers for only 1 of this operation's 3 device operations.",
        ],
    ])('counts a launch left open when it failed, and closes it when %s', (_when, nodes, note) => {
        expect(getNote(nodes, true)).toBe(note);
    });

    it('gives no cause when the scope never ended and the operation has no error', () => {
        expect(getNote([openScope('GenericOpDeviceOperation'), FREE_ALL])).toBe(CAUSE_UNKNOWN);
    });

    it('gives the cause when two launches share it', () => {
        const nodes = [
            ...buildScope('HaloDeviceOperation', CACHE_HIT, FREE_ALL),
            ...buildScope('Conv2dDeviceOperation', CACHE_HIT, FREE_ALL),
        ];

        expect(getNote(nodes)).toBe(CACHED);
    });

    it.each<[string, Node[]]>([
        ['built here', buildScope('ReduceDeviceOperation', CACHE_MISS, FREE_ALL, DRAM_BUFFER)],
        ['that failed', buildFailedScope('GenericOpDeviceOperation', FREE_ALL)],
        ['cut off before its free-all', [openScope('GenericOpDeviceOperation')]],
    ])('gives no cause when a cached launch is followed by one %s', (_other, other) => {
        expect(getNote([...buildScope('HaloDeviceOperation', CACHE_HIT, FREE_ALL), ...other])).toBe(CAUSE_UNKNOWN);
    });

    it.each<[string, Node[]]>([
        ['was cached', buildScope('Conv2dDeviceOperation', CACHE_HIT, FREE_ALL)],
        ['failed', buildFailedScope('Conv2dDeviceOperation', FREE_ALL)],
    ])('counts the launches it covers when another %s', (_other, other) => {
        const recorded = buildScope('HaloDeviceOperation', CACHE_MISS, FREE_ALL, CIRCULAR_BUFFER, DRAM_BUFFER);

        expect(getNote([...recorded, ...other])).toBe(
            "tt-metal recorded circular buffers for only 1 of this operation's 2 device operations.",
        );
    });

    it('says nothing when every launch recorded its circular buffers', () => {
        const launch = [...OUTPUT_TENSOR, FREE_ALL, CIRCULAR_BUFFER, DRAM_BUFFER];
        const nodes = [
            ...buildScope('HaloDeviceOperation', CACHE_MISS, ...launch),
            ...buildScope('Pool2D', CACHE_MISS, ...launch),
        ];

        expect(getNote(nodes)).toBeNull();
    });
});
