// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it, vi } from 'vitest';
import { ServerConfig } from '../src/definitions/ServerConfig';
import isDirectReportMode from '../src/functions/isDirectReportMode';

const getServerConfigMock = vi.hoisted(() => vi.fn((): Partial<ServerConfig> => ({})));

vi.mock('../src/functions/getServerConfig', () => ({ default: getServerConfigMock }));

describe('isDirectReportMode', () => {
    it.each([
        [{ TT_METAL_HOME_SET: true }, true],
        [{ TT_METAL_HOME_SET: false }, false],
        // Required on ServerConfig, but a spec mocking getServerConfig with a partial config leaves it out.
        [{}, false],
    ])('reads %o as direct-report mode %s', (serverConfig, expected) => {
        getServerConfigMock.mockReturnValue(serverConfig);

        expect(isDirectReportMode()).toBe(expected);
    });
});
