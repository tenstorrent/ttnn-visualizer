// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DEFAULT_SSH_PORT } from '../src/definitions/RemoteConnection';
import { HOSTED_DEFAULT_MAX_CONTENT_LENGTH, ServerConfig } from '../src/definitions/ServerConfig';
import {
    getOptionalPathDefault,
    getValidSshDefaultPort,
    getViteMaxContentLength,
    isServerModeEnabled,
} from '../src/functions/getServerConfig';

describe('getValidSshDefaultPort', () => {
    it.each([0, 65536, -1, 'abc', '22.5', undefined, null, Number.NaN])(
        'falls back to DEFAULT_SSH_PORT for invalid value %p',
        (value) => {
            expect(getValidSshDefaultPort(value)).toBe(DEFAULT_SSH_PORT);
        },
    );

    it.each([1, 65535, 2222, '2222'])('accepts valid port %p', (value) => {
        expect(getValidSshDefaultPort(value)).toBe(Number(value));
    });
});

describe('getOptionalPathDefault', () => {
    it.each([null, undefined, 123, {}, []])('returns empty string for non-string %p', (value) => {
        expect(getOptionalPathDefault(value)).toBe('');
    });

    it('trims whitespace and returns empty for whitespace-only', () => {
        expect(getOptionalPathDefault(' /a/b ')).toBe('/a/b');
        expect(getOptionalPathDefault('   ')).toBe('');
    });
});

describe('getViteMaxContentLength', () => {
    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('uses the hosted default only when the value is absent', () => {
        expect(getViteMaxContentLength(undefined, true)).toBe(HOSTED_DEFAULT_MAX_CONTENT_LENGTH);
        expect(getViteMaxContentLength(undefined, false)).toBeNull();
    });

    it('preserves an explicit byte limit and empty opt-out', () => {
        expect(getViteMaxContentLength(' 2048 ', true)).toBe(2048);
        expect(getViteMaxContentLength('', true)).toBeNull();
    });

    it.each(['   ', '1.5', '1e3', 'many', '0', '-1'])(
        'warns and falls back to the default for unreadable byte count %p',
        (value) => {
            const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

            expect(getViteMaxContentLength(value, true)).toBe(HOSTED_DEFAULT_MAX_CONTENT_LENGTH);
            expect(getViteMaxContentLength(value, false)).toBeNull();
            expect(warn).toHaveBeenCalledWith(expect.stringContaining('VITE_MAX_CONTENT_LENGTH'));
        },
    );
});

describe('isServerModeEnabled', () => {
    // A Vite env var is always a string, so the pre-`!!` reading of 'false' was `true`,
    // which hides the local-only UI that a dev install is meant to expose.
    it.each(['false', 'FALSE', '0', '', 'no', 'yes', 't', 'maybe'])('is false for %p', (value) => {
        expect(isServerModeEnabled(value)).toBe(false);
    });

    it.each([undefined, null, 1, {}, []])('is false for %p, which names no posture', (value) => {
        expect(isServerModeEnabled(value)).toBe(false);
    });

    // The shipped branch reads JSON the backend inlined, where the value is a real boolean.
    it.each([
        [true, true],
        [false, false],
    ])('passes the boolean %p through as %p', (value, expected) => {
        expect(isServerModeEnabled(value)).toBe(expected);
    });

    it.each(['true', 'TRUE', 'True', '1'])('is true for %p', (value) => {
        expect(isServerModeEnabled(value)).toBe(true);
    });

    // A trailing space in an .env line is invisible and reaches us intact, and the
    // backend's parse_bool trims — the two must not disagree about the same spelling.
    it.each([' true', 'true ', '  1  ', '\ttrue\n'])('trims surrounding whitespace in %p', (value) => {
        expect(isServerModeEnabled(value)).toBe(true);
    });
});

// Every `VITE_*` name `getServerConfig` reads; one it gains belongs here too.
const DEV_ENV_NAMES = [
    'VITE_SERVER_MODE',
    'VITE_MAX_CONTENT_LENGTH',
    'VITE_TT_METAL_HOME',
    'VITE_REPORT_DATA_DIRECTORY',
    'VITE_USERNAME',
    'VITE_SSH_DEFAULT_PORT',
    'VITE_SSH_DEFAULT_PERFORMANCE_PATH',
    'VITE_SSH_DEFAULT_MEMORY_REPORT_PATH',
] as const;

describe('getServerConfig (dev / Vite env)', () => {
    // Vitest loads the developer's own `.env`, so any name `getServerConfig` reads left set
    // there would decide these tests: a set `VITE_MAX_CONTENT_LENGTH`, for one, overrides the
    // default under test. Every one is cleared, and each test that needs one stubs it itself.
    beforeEach(() => {
        DEV_ENV_NAMES.forEach((name) => vi.stubEnv(name, undefined));
    });

    afterEach(() => {
        vi.unstubAllEnvs();
        vi.resetModules();
    });

    it('reads VITE_SSH_* defaults through the same validators', async () => {
        vi.stubEnv('VITE_SSH_DEFAULT_PORT', '45985');
        vi.stubEnv('VITE_SSH_DEFAULT_MEMORY_REPORT_PATH', ' /mem/ ');
        vi.stubEnv('VITE_SSH_DEFAULT_PERFORMANCE_PATH', '/perf');
        vi.stubEnv('VITE_USERNAME', 'dev-user');

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');
        const config = getServerConfig();

        expect(config.SSH_DEFAULT_PORT).toBe(45985);
        expect(config.SSH_DEFAULT_MEMORY_REPORT_PATH).toBe('/mem/');
        expect(config.SSH_DEFAULT_PERFORMANCE_PATH).toBe('/perf');
        expect(config.USERNAME).toBe('dev-user');
    });

    it.each([
        ['false', false],
        ['1', true],
    ])('reads VITE_SERVER_MODE=%s as %s', async (value, expected) => {
        vi.stubEnv('VITE_SERVER_MODE', value);

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().SERVER_MODE).toBe(expected);
        expect(getServerConfig().MAX_CONTENT_LENGTH).toBe(expected ? HOSTED_DEFAULT_MAX_CONTENT_LENGTH : null);
    });

    it('uses an explicit VITE_MAX_CONTENT_LENGTH under either posture', async () => {
        vi.stubEnv('VITE_SERVER_MODE', 'true');
        vi.stubEnv('VITE_MAX_CONTENT_LENGTH', '2048');

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().MAX_CONTENT_LENGTH).toBe(2048);
    });

    it.each([
        ['/opt/tt-metal', true],
        ['', false],
        [undefined, false],
    ])('reads VITE_TT_METAL_HOME=%o as TT_METAL_HOME_SET=%s', async (value, expected) => {
        vi.stubEnv('VITE_TT_METAL_HOME', value);

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().TT_METAL_HOME_SET).toBe(expected);
    });

    // The shipped shell never publishes the path, so anything reading it would work only under Vite.
    it('keeps the VITE_TT_METAL_HOME path out of the config', async () => {
        vi.stubEnv('VITE_TT_METAL_HOME', '/opt/tt-metal');

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(Object.values(getServerConfig())).not.toContain('/opt/tt-metal');
    });

    // No VITE_ counterpart on purpose: `/api` proxies to Flask, so the backend's own
    // switch decides whether anything is recorded. A dev-only flag could only disagree
    // with it, and an off default would stop dev exercising the path production takes.
    it('assumes recording is active, leaving the decision to the backend', async () => {
        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().USAGE_RECORDING_ACTIVE).toBe(true);
    });

    it('falls back when VITE_SSH_DEFAULT_PORT is invalid', async () => {
        vi.stubEnv('VITE_SSH_DEFAULT_PORT', 'not-a-port');

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().SSH_DEFAULT_PORT).toBe(DEFAULT_SSH_PORT);
    });

    // The backend refuses to start on a spelling it can't read; the SPA can only fall back
    // to the local posture, so the typo has to be visible or the wrong posture gets tested.
    it.each(['yes', 't', 'Ture', ''])('warns that VITE_SERVER_MODE=%p is unrecognised', async (value) => {
        const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
        vi.stubEnv('VITE_SERVER_MODE', value);

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().SERVER_MODE).toBe(false);
        expect(warn).toHaveBeenCalledWith(expect.stringContaining('VITE_SERVER_MODE'));

        warn.mockRestore();
    });

    it.each(['true', 'false', '1', '0'])('stays quiet for the documented value %p', async (value) => {
        const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
        vi.stubEnv('VITE_SERVER_MODE', value);

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');
        getServerConfig();

        expect(warn).not.toHaveBeenCalled();

        warn.mockRestore();
    });
});

describe('getServerConfig (shipped / inlined window config)', () => {
    afterEach(() => {
        vi.unstubAllEnvs();
        vi.resetModules();
        delete window.TTNN_VISUALIZER_CONFIG;
    });

    // The branch the hosted deployment takes, and the one that still read `|| false`.
    it.each([
        [{ SERVER_MODE: true }, true],
        [{ SERVER_MODE: false }, false],
        [{}, false],
        // Not the shape the backend emits — this is the regression that would silently
        // invert the posture if serialisation ever stringified a boolean again.
        [{ SERVER_MODE: 'false' as unknown as boolean }, false],
    ])('reads %o as SERVER_MODE=%s', async (windowConfig, expected) => {
        vi.stubEnv('DEV', false);
        window.TTNN_VISUALIZER_CONFIG = windowConfig;

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().SERVER_MODE).toBe(expected);
    });

    it.each([
        [{ USAGE_RECORDING_ACTIVE: true }, true],
        [{ USAGE_RECORDING_ACTIVE: false }, false],
        // Absent is off. The backend publishes the key under both postures precisely so
        // this case means "nothing inlined", never "recording is on but unsaid".
        [{}, false],
        [{ USAGE_RECORDING_ACTIVE: 'false' as unknown as boolean }, false],
    ])('reads %o as USAGE_RECORDING_ACTIVE=%s', async (windowConfig, expected) => {
        vi.stubEnv('DEV', false);
        window.TTNN_VISUALIZER_CONFIG = windowConfig;

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().USAGE_RECORDING_ACTIVE).toBe(expected);
    });

    // The shipped build's only source of direct-report mode, where a read of the wrong key still type-checks.
    it.each([
        [{ TT_METAL_HOME_SET: true }, true],
        [{ TT_METAL_HOME_SET: false }, false],
        [{}, false],
        [{ TT_METAL_HOME_SET: 'false' as unknown as boolean }, false],
        // What the shell published before #2624: the path isn't read, so no shell needs to send it.
        [{ TT_METAL_HOME: '/opt/tt-metal' } as Partial<ServerConfig>, false],
    ])('reads %o as TT_METAL_HOME_SET=%s', async (windowConfig, expected) => {
        vi.stubEnv('DEV', false);
        window.TTNN_VISUALIZER_CONFIG = windowConfig;

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().TT_METAL_HOME_SET).toBe(expected);
    });

    it('keeps the backend-published request limit', async () => {
        vi.stubEnv('DEV', false);
        window.TTNN_VISUALIZER_CONFIG = { MAX_CONTENT_LENGTH: 1024 };

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');

        expect(getServerConfig().MAX_CONTENT_LENGTH).toBe(1024);
    });

    it('defaults the rest of the config when nothing was inlined', async () => {
        vi.stubEnv('DEV', false);

        const { default: getServerConfig } = await import('../src/functions/getServerConfig');
        const config = getServerConfig();

        expect(config.SERVER_MODE).toBe(false);
        expect(config.BASE_PATH).toBe('/');
        expect(config.SSH_DEFAULT_PORT).toBe(DEFAULT_SSH_PORT);
    });
});
