// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import {
    buildGitCommitUrl,
    describeBakedGrids,
    escapePlotlyTemplateText,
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
    getGitRemoteHost,
    getOpCountText,
    stripGitRemoteSuffix,
    toReadableCoreRangeSet,
    toReadableType,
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

// Joined rather than written out: the literal is what `no-script-url` exists to keep out of source.
const SCRIPT_GIT_URL = ['javascript', 'alert(1)//https://github.com/foo/bar'].join(':');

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

    it('builds a commit URL for a self-hosted remote on its own port and path', () => {
        expect(buildGitCommitUrl('https://gitlab.example.com:8443/group/sub/repo.git/', 'abc123')).toBe(
            'https://gitlab.example.com:8443/group/sub/repo/commit/abc123',
        );
    });

    it.each([
        ['credentials that read as the host', 'https://github.com@evil.example/foo/bar'],
        ['a username and password', 'https://user:secret@github.com/foo/bar'],
        ['a script URL', SCRIPT_GIT_URL],
        ['a data URL', 'data:text/html,https://github.com/foo/bar'],
        ['no host', 'https://'],
        ['text that is not a URL', 'not a url'],
    ])('returns null for %s', (_name, gitUrl) => {
        expect(buildGitCommitUrl(gitUrl, 'abc123')).toBeNull();
        expect(getGitRemoteHost(gitUrl)).toBeNull();
    });

    it.each(['../../settings', 'abc123?x=1', 'abc123#frag', 'abc 123', '', 'g'.repeat(40), 'a'.repeat(65)])(
        'returns null for a SHA of %j',
        (gitSha) => {
            expect(buildGitCommitUrl('https://github.com/foo/bar', gitSha)).toBeNull();
        },
    );

    it('drops a query and fragment on the remote rather than appending the commit to them', () => {
        expect(buildGitCommitUrl('https://github.com/foo/bar.git?ref=x#readme', 'abc123')).toBe(
            'https://github.com/foo/bar/commit/abc123',
        );
    });
});

describe('getGitRemoteHost', () => {
    it.each([
        ['https://github.com/foo/bar.git', 'github.com'],
        ['http://gitlab.example.com:8080/foo/bar', 'gitlab.example.com:8080'],
        // As the browser resolves it, so a lookalike name is not shown as the one it imitates.
        ['https://g\u0456thub.com/foo/bar', 'xn--gthub-n2e.com'],
    ])('names the host of %s', (gitUrl, host) => {
        expect(getGitRemoteHost(gitUrl)).toBe(host);
    });

    it('returns null for an SSH remote', () => {
        expect(getGitRemoteHost('git@github.com:foo/bar.git')).toBeNull();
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

describe('escapePlotlyTemplateText', () => {
    it('leaves no brace for a template to read as a field', () => {
        expect(escapePlotlyTemplateText('%{data.name}')).toBe('%&#123;data.name}');
    });

    it('escapes markup as escapePlotlyText does', () => {
        expect(escapePlotlyTemplateText('Op<T> & %{y}')).toBe('Op&lt;T&gt; &amp; %&#123;y}');
    });

    it('leaves an ordinary op code as written', () => {
        expect(escapePlotlyTemplateText('ttnn::conv2d (MatmulDeviceOperation)')).toBe(
            'ttnn::conv2d (MatmulDeviceOperation)',
        );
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

describe('toReadableType', () => {
    it('shortens a known type and lower-cases any other', () => {
        expect(toReadableType('DataType.BFLOAT16')).toBe('bf16');
        expect(toReadableType('DataType.COMPLEX64')).toBe('complex64');
    });

    it.each(['__proto__', 'constructor', 'toString', 'hasOwnProperty'])(
        'reads %s as a name, not as something every object has',
        (name) => {
            expect(toReadableType(name)).toBe(name.toLowerCase());
        },
    );
});
