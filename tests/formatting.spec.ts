// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import {
    buildGitCommitUrl,
    describeBakedGrids,
    escapePlotlyText,
    formatDuration,
    formatGridSize,
    formatGridSizes,
    formatNonZeroShareOfTotal,
    formatOperationIdLabel,
    formatOperationLabel,
    formatPowerOfTwoBytes,
    formatPowerOfTwoBytesRange,
    formatShareOfTotal,
    formatShortSha,
    getCoreCountLabel,
    getCoreCountText,
    getOpCountText,
    stripGitRemoteSuffix,
    toReadableCoreRangeSet,
} from '../src/functions/formatting';

describe('formatShortSha', () => {
    it('truncates to seven characters', () => {
        expect(formatShortSha('abcdef0123456789')).toBe('abcdef0');
    });

    it('returns short SHAs unchanged', () => {
        expect(formatShortSha('abc')).toBe('abc');
    });
});

describe('stripGitRemoteSuffix', () => {
    it('removes a trailing .git suffix', () => {
        expect(stripGitRemoteSuffix('https://github.com/foo/bar.git')).toBe('https://github.com/foo/bar');
    });

    it('leaves URLs without a .git suffix unchanged', () => {
        expect(stripGitRemoteSuffix('https://github.com/foo/bar')).toBe('https://github.com/foo/bar');
    });
});

describe('buildGitCommitUrl', () => {
    it('builds an HTTP commit URL and strips .git', () => {
        expect(buildGitCommitUrl('https://github.com/foo/bar.git', 'abc123')).toBe(
            'https://github.com/foo/bar/commit/abc123',
        );
    });

    it('returns null for SSH remotes', () => {
        expect(buildGitCommitUrl('git@github.com:foo/bar.git', 'abc123')).toBeNull();
    });

    it('builds an HTTP commit URL for http remotes', () => {
        expect(buildGitCommitUrl('http://github.com/foo/bar', 'abc123')).toBe(
            'http://github.com/foo/bar/commit/abc123',
        );
    });

    it('returns null for git protocol remotes', () => {
        expect(buildGitCommitUrl('git://github.com/foo/bar.git', 'abc123')).toBeNull();
    });
});

describe('formatDuration', () => {
    it('formats sub-microsecond as ns', () => {
        expect(formatDuration(500)).toBe('500 ns');
    });

    it('formats sub-millisecond as µs', () => {
        expect(formatDuration(1_500)).toBe('1.5 µs');
    });

    it('formats sub-second as ms', () => {
        // `formatSize` uses `maximumFractionDigits` only, so trailing zeros
        // are trimmed (1.5 → "1.5", 1.23 → "1.23"). That's an intentional
        // shift from the previous `toFixed(2)` behaviour.
        expect(formatDuration(1_500_000)).toBe('1.5 ms');
        expect(formatDuration(1_234_500)).toBe('1.23 ms');
    });

    it('formats seconds as s', () => {
        expect(formatDuration(1_500_000_000)).toBe('1.5 s');
        expect(formatDuration(1_234_500_000)).toBe('1.23 s');
    });

    it('returns "0 ns" for zero, negative, and non-finite input', () => {
        expect(formatDuration(0)).toBe('0 ns');
        expect(formatDuration(-1)).toBe('0 ns');
        expect(formatDuration(Number.NaN)).toBe('0 ns');
        expect(formatDuration(Number.POSITIVE_INFINITY)).toBe('0 ns');
    });
});

describe('formatShareOfTotal', () => {
    it('prints one decimal, so a short op on a large graph does not read as 0%', () => {
        expect(formatShareOfTotal(12, 78)).toBe('15.4%');
        expect(formatShareOfTotal(1, 2_000)).toBe('0.1%');
    });

    it('reads an empty total as 0.0% rather than dividing by zero', () => {
        expect(formatShareOfTotal(5, 0)).toBe('0.0%');
    });
});

describe('formatNonZeroShareOfTotal', () => {
    it('marks a share that took time but rounds to nothing as below the smallest step', () => {
        expect(formatNonZeroShareOfTotal(0.5, 1_000)).toBe('<0.1%');
    });

    it('prints the smallest step and anything above it as formatShareOfTotal does', () => {
        expect(formatNonZeroShareOfTotal(1, 1_000)).toBe('0.1%');
        expect(formatNonZeroShareOfTotal(12, 78)).toBe('15.4%');
    });

    it('keeps a share of nothing, or of an empty total, at 0.0%', () => {
        expect(formatNonZeroShareOfTotal(0, 100)).toBe('0.0%');
        expect(formatNonZeroShareOfTotal(5, 0)).toBe('0.0%');
    });
});

describe('getCoreCountText', () => {
    it('pluralises cores', () => {
        expect(getCoreCountText(1)).toBe('1 core');
        expect(getCoreCountText(2)).toBe('2 cores');
    });

    it('is what getCoreCountLabel prefixes', () => {
        expect(getCoreCountLabel(2)).toBe('x 2 cores');
    });
});

describe('getOpCountText', () => {
    it('pluralises ops', () => {
        expect(getOpCountText(1)).toBe('1 op');
        expect(getOpCountText(13)).toBe('13 ops');
        expect(getOpCountText(0)).toBe('0 ops');
    });
});

describe('formatGridSize', () => {
    it('writes columns before rows, as SoC descriptors size a grid', () => {
        expect(formatGridSize({ x_size: 11, y_size: 8 })).toBe('11x8');
    });
});

describe('formatGridSizes', () => {
    it('lists each grid', () => {
        expect(formatGridSizes([{ x_size: 10, y_size: 12 }])).toBe('10x12');
        expect(
            formatGridSizes([
                { x_size: 11, y_size: 8 },
                { x_size: 12, y_size: 19 },
            ]),
        ).toBe('11x8 and 12x19');
    });
});

describe('describeBakedGrids', () => {
    it('agrees in number with the descriptors it sizes', () => {
        expect(describeBakedGrids([{ x_size: 10, y_size: 12 }])).toBe('descriptor is 10x12');
        expect(
            describeBakedGrids([
                { x_size: 11, y_size: 8 },
                { x_size: 12, y_size: 19 },
            ]),
        ).toBe('descriptors are 11x8 and 12x19');
    });
});

describe('formatOperationLabel', () => {
    it('appends the file identifier in brackets', () => {
        expect(formatOperationLabel('12 ttnn.matmul', 'model.py:3')).toBe('12 ttnn.matmul (model.py:3)');
    });

    it.each([
        ['empty', ''],
        ['missing', undefined],
    ])('returns the label alone when the identifier is %s', (_case, fileIdentifier) => {
        expect(formatOperationLabel('12 ttnn.matmul', fileIdentifier)).toBe('12 ttnn.matmul');
    });
});

describe('formatOperationIdLabel', () => {
    it('leads with the operation id, then the call site on multi-file reports', () => {
        expect(formatOperationIdLabel(12, 'ttnn.matmul', 'model.py:3')).toBe('12 ttnn.matmul (model.py:3)');
        expect(formatOperationIdLabel(12, 'ttnn.matmul', undefined)).toBe('12 ttnn.matmul');
    });
});

describe('formatPowerOfTwoBytes', () => {
    it('names each power of two exactly, in binary units', () => {
        expect(formatPowerOfTwoBytes(0)).toBe('1 B');
        expect(formatPowerOfTwoBytes(9)).toBe('512 B');
        expect(formatPowerOfTwoBytes(10)).toBe('1 KiB');
        expect(formatPowerOfTwoBytes(21)).toBe('2 MiB');
        expect(formatPowerOfTwoBytesRange(9)).toBe('512 B – 1 KiB');
    });

    it('stays in TiB past the largest unit', () => {
        expect(formatPowerOfTwoBytes(50)).toBe('1,024 TiB');
    });
});

describe('escapePlotlyText', () => {
    it('escapes the ampersand first, so an existing entity shows as written', () => {
        expect(escapePlotlyText('a & <b>&lt;')).toBe('a &amp; &lt;b&gt;&amp;lt;');
    });
});

describe('toReadableCoreRangeSet', () => {
    it.each([
        ['a single core', [{ start: { x: 2, y: 1 }, end: { x: 2, y: 1 } }], '(2,1)'],
        ['a range', [{ start: { x: 0, y: 0 }, end: { x: 3, y: 0 } }], '(0,0) – (3,0)'],
        [
            'several ranges',
            [
                { start: { x: 0, y: 0 }, end: { x: 7, y: 3 } },
                { start: { x: 0, y: 4 }, end: { x: 0, y: 4 } },
            ],
            '(0,0) – (7,3), (0,4)',
        ],
        ['no ranges', [], ''],
    ])('formats %s', (_label, ranges, expected) => {
        expect(toReadableCoreRangeSet(ranges)).toBe(expected);
    });
});
