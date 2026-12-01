// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import {
    extractOperationSourceData,
    formatFrameLabel,
    getCallSiteFrame,
    getFrameSourceFileId,
    getOperationFileIdentifier,
    isFrameSourceInReport,
    parseStackTraceFrames,
} from '../src/functions/stackTraceSource';
import { getPathBasename } from '../src/functions/formatting';

const PYTHON_TRACE =
    'File "/models/resnet/ttnn_functional_resnet50.py", line 641, in forward\n    return ttnn.matmul(a, b)';

// Blank lines between frames, as the capture writes them: innermost (the call site) first.
const MULTI_FRAME_TRACE = [
    '  File "/m/models/resnet.py", line 135, in run_downsample_if_req',
    '    ds_out = ttnn.conv2d(',
    '',
    '  File "/m/tests/infra.py", line 317, in run',
    '    self.output = self.model(',
].join('\n');

describe('parseStackTraceFrames', () => {
    it('reads every frame of a trace with blank lines between frames', () => {
        expect(parseStackTraceFrames(MULTI_FRAME_TRACE)).toEqual([
            {
                index: 0,
                lineIndex: 0,
                file: '/m/models/resnet.py',
                line: 135,
                prefix: '  File ',
                suffix: ', in run_downsample_if_req',
                function: 'run_downsample_if_req',
            },
            {
                index: 1,
                lineIndex: 3,
                file: '/m/tests/infra.py',
                line: 317,
                prefix: '  File ',
                suffix: ', in run',
                function: 'run',
            },
        ]);
    });

    it('reads frames on adjacent lines', () => {
        const trace = '  File "/m/outer.py", line 1, in outer\n  File "/m/inner.py", line 2, in inner\n    x()';

        expect(parseStackTraceFrames(trace).map(({ file, line, lineIndex }) => [file, line, lineIndex])).toEqual([
            ['/m/outer.py', 1, 0],
            ['/m/inner.py', 2, 1],
        ]);
    });

    it('skips a File line with no line number, never pairing it with the next frame', () => {
        const trace = '  File "/m/partial.py"\n  File "/m/real.py", line 7, in fn\n    x()';

        expect(parseStackTraceFrames(trace).map(({ index, file, line }) => [index, file, line])).toEqual([
            [0, '/m/real.py', 7],
        ]);
        expect(getCallSiteFrame(trace)).toMatchObject({ file: '/m/real.py', line: 7 });
    });

    it('reads a path with a quote in it as no frame', () => {
        expect(parseStackTraceFrames('  File "/m/we"ird.py", line 20, in f\n    x()')).toEqual([]);
    });

    it('reads CRLF traces without carrying the carriage return', () => {
        const frames = parseStackTraceFrames(MULTI_FRAME_TRACE.replace(/\n/g, '\r\n'));

        expect(frames.map(({ lineIndex, suffix }) => [lineIndex, suffix])).toEqual([
            [0, ', in run_downsample_if_req'],
            [3, ', in run'],
        ]);
    });

    it('reads no frame from a line that only quotes one', () => {
        expect(parseStackTraceFrames(`    raise ValueError('File "/a.py", line 3, in f')`)).toEqual([]);
    });

    it('reads nothing from a trace that is not a Python traceback', () => {
        expect(parseStackTraceFrames('#0 0x7f in ttnn::run()')).toEqual([]);
        expect(parseStackTraceFrames('')).toEqual([]);
    });
});

describe('getCallSiteFrame', () => {
    it("returns frame 0's file, line and function from a multi-frame trace", () => {
        expect(getCallSiteFrame(MULTI_FRAME_TRACE)).toMatchObject({
            index: 0,
            file: '/m/models/resnet.py',
            line: 135,
            function: 'run_downsample_if_req',
        });
    });

    it('trims whitespace around the function name, as the backend strips it', () => {
        expect(getCallSiteFrame('  File "/m/a.py", line 3, in forward  \n    x()')?.function).toBe('forward');
    });

    it('returns null when the trace has no frame', () => {
        expect(getCallSiteFrame('#0 0x7f in ttnn::run()')).toBeNull();
        expect(getCallSiteFrame('')).toBeNull();
        expect(getCallSiteFrame('  File "/m/we"ird.py", line 20, in f\n    x()')).toBeNull();
    });

    it('returns null for the null the operations endpoint sends for an untraced operation', () => {
        expect(getCallSiteFrame(null)).toBeNull();
    });

    it.each([
        ['a multi-frame trace', MULTI_FRAME_TRACE],
        ['a CRLF trace', MULTI_FRAME_TRACE.replace(/\n/g, '\r\n')],
        ['a CR-only trace', MULTI_FRAME_TRACE.replace(/\n/g, '\r')],
        ['a frame after a partial File line', '  File "/m/partial.py"\n  File "/m/real.py", line 7, in fn\n    x()'],
        ['a frame after leading blank lines', '\n\r\n  File "/m/late.py", line 9, in late'],
        ['a trace ending in a line break', '  File "/m/end.py", line 4, in end\n'],
        ['a one-line trace', PYTHON_TRACE],
        ['a trace with no frame', 'no frame here'],
    ])('agrees with the first frame parseStackTraceFrames reads, on %s', (_, trace) => {
        expect(getCallSiteFrame(trace)).toEqual(parseStackTraceFrames(trace)[0] ?? null);
    });
});

describe('getFrameSourceFileId', () => {
    const [callSite, caller] = parseStackTraceFrames(MULTI_FRAME_TRACE);
    const mapping = (idsByPath: Record<string, number>) => ({
        ids: new Set(Object.values(idsByPath)),
        idsByPath: new Map(Object.entries(idsByPath)),
        storedPaths: new Set<string>(),
    });

    // Report files listed by id, with no path mapped to any of them.
    const listing = (ids: number[]) => ({
        ids: new Set(ids),
        idsByPath: new Map<string, number>(),
        storedPaths: new Set<string>(),
    });

    it("passes the trace's source file id to frame 0 only", () => {
        expect(getFrameSourceFileId(callSite, 7, listing([7]))).toBe(7);
        expect(getFrameSourceFileId(callSite, 7, undefined)).toBe(7);
        expect(getFrameSourceFileId(caller, 7, listing([7]))).toBeNull();
        expect(getFrameSourceFileId(callSite, null, mapping({}))).toBeNull();
    });

    it('passes a later frame the id the report maps its path to', () => {
        expect(getFrameSourceFileId(caller, 7, mapping({ [caller.file]: 9 }))).toBe(9);
        expect(getFrameSourceFileId(caller, 7, undefined)).toBeNull();
    });

    it("keeps the trace's id for frame 0 even where its path maps to another file", () => {
        const sourceFiles = mapping({ [callSite.file]: 9 });
        const withTraceId = { ...sourceFiles, ids: new Set([7, 9]) };

        expect(getFrameSourceFileId(callSite, 7, withTraceId)).toBe(7);
    });

    it('passes frame 0 the id its path maps to when the trace has no id', () => {
        // The path is an alias, so the backend's exact path lookup alone would not find it.
        expect(getFrameSourceFileId(callSite, null, mapping({ [callSite.file]: 9 }))).toBe(9);
    });

    it('passes frame 0 the id its path maps to when the report does not list the trace id', () => {
        expect(getFrameSourceFileId(callSite, 7, mapping({ [callSite.file]: 9 }))).toBe(9);
        // With nothing mapped, the trace's id still goes, and the backend falls back to the path.
        expect(getFrameSourceFileId(callSite, 7, listing([8]))).toBe(7);
    });
});

describe('isFrameSourceInReport', () => {
    const [callSite, caller] = parseStackTraceFrames(MULTI_FRAME_TRACE);
    const holding = (ids: number[], paths: string[], storedPaths: string[] = []) => ({
        ids: new Set(ids),
        idsByPath: new Map(paths.map((path, index): [string, number] => [path, 100 + index])),
        storedPaths: new Set(storedPaths),
    });

    it('holds a frame whose path the report maps to a file', () => {
        expect(isFrameSourceInReport(caller, null, holding([], ['/m/tests/infra.py']))).toBe(true);
    });

    it('holds a frame by a stored path two files share, though no id is mapped to it', () => {
        expect(isFrameSourceInReport(caller, null, holding([], [], ['/m/tests/infra.py']))).toBe(true);
    });

    it("holds frame 0 by the trace's source file id, and no other frame by it", () => {
        expect(isFrameSourceInReport(callSite, 7, holding([7], []))).toBe(true);
        expect(isFrameSourceInReport(caller, 7, holding([7], []))).toBe(false);
    });

    it('does not hold a frame by an id the report does not list', () => {
        expect(isFrameSourceInReport(callSite, 7, holding([8], []))).toBe(false);
    });
});

describe('getCallSiteFrame on a single frame or none', () => {
    it("reads a single frame's file and line", () => {
        expect(getCallSiteFrame(PYTHON_TRACE)).toMatchObject({
            file: '/models/resnet/ttnn_functional_resnet50.py',
            line: 641,
        });
    });

    it('is null when no line is a whole frame', () => {
        expect(getCallSiteFrame('no file here')).toBeNull();
        expect(getCallSiteFrame('File "/x.py" with no line')).toBeNull();
        expect(getCallSiteFrame('')).toBeNull();
    });
});

describe('extractOperationSourceData', () => {
    it('returns file path and line number when the trace has both', () => {
        expect(
            extractOperationSourceData({
                stack_trace: PYTHON_TRACE,
                stack_trace_source_file_id: null,
            }),
        ).toEqual({
            filePath: '/models/resnet/ttnn_functional_resnet50.py',
            lineNumber: 641,
        });
    });

    it('returns source data when only a source file id is present', () => {
        expect(
            extractOperationSourceData({
                stack_trace: '',
                stack_trace_source_file_id: 7,
            }),
        ).toEqual({
            filePath: '',
            lineNumber: null,
        });
    });

    it('returns null when there is neither a file path nor a source file id', () => {
        expect(
            extractOperationSourceData({
                stack_trace: '',
                stack_trace_source_file_id: null,
            }),
        ).toBeNull();
    });

    it('returns source data for an untraced operation with a source file id', () => {
        expect(extractOperationSourceData({ stack_trace: null, stack_trace_source_file_id: 7 })).toEqual({
            filePath: '',
            lineNumber: null,
        });
    });

    it('returns null for an untraced operation with no source file id', () => {
        expect(extractOperationSourceData({ stack_trace: null, stack_trace_source_file_id: null })).toBeNull();
    });
});

describe('formatFrameLabel', () => {
    it.each([
        ['a POSIX path', '/m/models/model.py', 'model.py:3'],
        ['a Windows path', 'C:\\m\\model.py', 'model.py:3'],
        ['a bare file name', 'model.py', 'model.py:3'],
        ['an empty path', '', ''],
        ['a slash-terminated path', '/m/', ''],
    ])('labels %s', (_case, file, expected) => {
        expect(formatFrameLabel({ file, line: 3 })).toBe(expected);
    });
});

describe('getOperationFileIdentifier', () => {
    // The label the Source button's target reads as: its file's basename and line.
    const sourceButtonLabel = (stackTrace: string): string => {
        const sourceData = extractOperationSourceData({ stack_trace: stackTrace, stack_trace_source_file_id: null });

        return sourceData ? `${getPathBasename(sourceData.filePath)}:${sourceData.lineNumber}` : '';
    };

    it("reads the call site's basename and line", () => {
        expect(getOperationFileIdentifier(PYTHON_TRACE)).toBe('ttnn_functional_resnet50.py:641');
        expect(getOperationFileIdentifier(MULTI_FRAME_TRACE)).toBe('resnet.py:135');
    });

    it('reads the basename of a Windows path', () => {
        expect(getOperationFileIdentifier('  File "C:\\m\\model.py", line 9, in f')).toBe('model.py:9');
    });

    it('is empty when there is no trace or it has no frame', () => {
        expect(getOperationFileIdentifier('')).toBe('');
        expect(getOperationFileIdentifier('#0 0x7f in ttnn::run()')).toBe('');
        expect(getOperationFileIdentifier(null)).toBe('');
    });

    it('is empty when the frame names no file', () => {
        expect(getOperationFileIdentifier('  File "", line 3, in f')).toBe('');
        expect(getOperationFileIdentifier('  File "/m/", line 3, in f')).toBe('');
    });

    // Traces where a label read any other way could name a frame the Source button does not open.
    it.each([
        [
            'a code line quoting a frame',
            `    raise ValueError('File "/m/quoted.py", line 3, in f')\n  File "/m/real.py", line 7, in fn`,
            'real.py:7',
        ],
        [
            'a frame line with no function',
            '  File "/m/nofn.py", line 4\n  File "/m/real.py", line 7, in fn',
            'real.py:7',
        ],
        ['a path with a quote in it', '  File "/m/we"ird.py", line 20, in f', ''],
        ['a root-level path', '  File "/run.py", line 5, in f\n  File "/app/b.py", line 9, in g', 'run.py:5'],
        ['an empty path', '  File "", line 3, in f', ''],
        ['a CRLF trace', MULTI_FRAME_TRACE.replace(/\n/g, '\r\n'), 'resnet.py:135'],
    ])('names the frame the Source button opens for %s', (_case, stackTrace, expected) => {
        expect(getOperationFileIdentifier(stackTrace)).toBe(expected);
        expect(getOperationFileIdentifier(stackTrace)).toBe(sourceButtonLabel(stackTrace));
    });
});
