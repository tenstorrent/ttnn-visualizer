// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { InternalAxiosRequestConfig } from 'axios';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const testContext = vi.hoisted(() => ({
    serverMode: true,
    io: vi.fn(() => ({ on: vi.fn(), off: vi.fn() })),
}));

vi.mock('../src/functions/getServerConfig', () => ({
    default: () => ({ SERVER_MODE: testContext.serverMode, BASE_PATH: '/' }),
}));

vi.mock('socket.io-client', () => ({ io: testContext.io }));

// `utils.is_valid_hosted_instance_id` on the server.
const HOSTED_INSTANCE_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
const FRESH_INSTANCE_ID_PATTERN = /^[0-9a-f]{48}$/;
const STORED_ID = 'stored-ID_1';
const MALFORMED_IDS: [label: string, instanceId: string][] = [
    ['a dot', 'a.b'],
    ['65 characters', 'x'.repeat(65)],
    ['a newline', 'a\nb'],
];

// The ID is resolved once per page load, so each load re-evaluates the module the way a new page would.
const loadPage = async ({ urlId, storedId }: { urlId?: string; storedId?: string }) => {
    const search = urlId === undefined ? '' : `?instanceId=${encodeURIComponent(urlId)}`;
    window.history.replaceState(null, '', `/operations${search}`);

    if (storedId !== undefined) {
        sessionStorage.setItem('instanceId', storedId);
    }

    vi.resetModules();

    return import('../src/libs/axiosInstance');
};

const sentInstanceId = async (client: Awaited<ReturnType<typeof loadPage>>) => {
    let params: Record<string, unknown> | undefined;

    await client.default.get('/api/instance', {
        adapter: (config: InternalAxiosRequestConfig) => {
            params = config.params;

            return Promise.resolve({ data: {}, status: 200, statusText: 'OK', headers: {}, config });
        },
    });

    return params?.instanceId;
};

const socketUrl = async () => {
    testContext.io.mockClear();
    await import('../src/libs/SocketProvider');

    return (testContext.io.mock.lastCall as unknown as [string])[0];
};

const expectUsedEverywhere = async (client: Awaited<ReturnType<typeof loadPage>>, instanceId: string) => {
    expect(client.getOrCreateInstanceId()).toBe(instanceId);
    expect(sessionStorage.getItem('instanceId')).toBe(instanceId);
    expect(await sentInstanceId(client)).toBe(instanceId);
    expect(await socketUrl()).toBe(`/?instanceId=${instanceId}`);
};

beforeEach(() => {
    testContext.serverMode = true;
    sessionStorage.clear();
});

afterEach(() => {
    vi.restoreAllMocks();
    window.history.replaceState(null, '', '/');
});

describe('hosted instance ID from the URL', () => {
    it.each(MALFORMED_IDS)('drops one with %s in favour of a valid stored ID', async (_label, urlId) => {
        const client = await loadPage({ urlId, storedId: STORED_ID });

        await expectUsedEverywhere(client, STORED_ID);
    });

    it.each(MALFORMED_IDS)('drops one with %s in favour of a fresh ID when none is stored', async (_label, urlId) => {
        const client = await loadPage({ urlId });
        const instanceId = client.getOrCreateInstanceId();

        expect(instanceId).not.toBe(urlId);
        expect(instanceId).toMatch(HOSTED_INSTANCE_ID_PATTERN);
        expect(sessionStorage.getItem('displayInitialMessage')).toBe('true');
        await expectUsedEverywhere(client, instanceId);
    });

    it('starts a fresh ID when the URL and stored IDs are both malformed', async () => {
        const client = await loadPage({ urlId: 'a.b', storedId: 'c.d' });
        const instanceId = client.getOrCreateInstanceId();

        expect(instanceId).toMatch(HOSTED_INSTANCE_ID_PATTERN);
        await expectUsedEverywhere(client, instanceId);
    });

    it.each([
        ['a typical ID', 'abc_DEF-123'],
        ['64 characters', 'y'.repeat(64)],
    ])('takes a valid one, %s, over the stored ID', async (_label, urlId) => {
        const client = await loadPage({ urlId, storedId: STORED_ID });

        await expectUsedEverywhere(client, urlId);
    });
});

describe('local instance ID from the URL', () => {
    it.each([...MALFORMED_IDS, ['a typical ID', 'abc_DEF-123']])(
        'takes any non-empty one unchanged, including %s',
        async (_label, urlId) => {
            testContext.serverMode = false;
            const client = await loadPage({ urlId, storedId: STORED_ID });

            await expectUsedEverywhere(client, urlId);
        },
    );
});

describe('fresh instance ID', () => {
    it('always matches the hosted pattern', async () => {
        const instanceIds = new Set<string>();

        for (let sample = 0; sample < 200; sample += 1) {
            sessionStorage.clear();
            // eslint-disable-next-line no-await-in-loop
            const client = await loadPage({});
            const instanceId = client.getOrCreateInstanceId();

            expect(instanceId).toMatch(HOSTED_INSTANCE_ID_PATTERN);
            instanceIds.add(instanceId);
        }

        expect(instanceIds.size).toBe(200);
    });

    it.each([
        [0, '00'.repeat(24)],
        [255, 'ff'.repeat(24)],
    ])('is the 24 random bytes in hex when every byte is %i', async (value, expected) => {
        vi.spyOn(crypto, 'getRandomValues').mockImplementation((array) => {
            if (array instanceof Uint8Array) {
                array.fill(value);
            }
            return array;
        });
        const client = await loadPage({});

        expect(client.getOrCreateInstanceId()).toBe(expected);
        await expectUsedEverywhere(client, expected);
    });

    it('does not come from Math.random', async () => {
        vi.spyOn(Math, 'random').mockReturnValue(0.5);
        const first = (await loadPage({})).getOrCreateInstanceId();
        sessionStorage.clear();
        const second = (await loadPage({})).getOrCreateInstanceId();

        expect(first).toMatch(FRESH_INSTANCE_ID_PATTERN);
        expect(second).toMatch(FRESH_INSTANCE_ID_PATTERN);
        expect(second).not.toBe(first);
    });

    // jsdom has `crypto.randomUUID`, but a page served over plain HTTP does not.
    it('is made where crypto.randomUUID is unavailable', async () => {
        vi.spyOn(crypto, 'randomUUID').mockImplementation(() => {
            throw new TypeError('crypto.randomUUID is not a function');
        });
        const client = await loadPage({});

        expect(client.getOrCreateInstanceId()).toMatch(FRESH_INSTANCE_ID_PATTERN);
    });
});
