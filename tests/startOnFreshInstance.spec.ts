// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AxiosError, AxiosResponse } from 'axios';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import axiosInstance, { startOnFreshInstance } from '../src/libs/axiosInstance';

vi.mock('../src/functions/getServerConfig', () => ({
    default: () => ({ SERVER_MODE: true, BASE_PATH: '/' }),
}));

const refusal = (status: number, data: unknown) =>
    new AxiosError('Request failed', 'ERR_BAD_REQUEST', undefined, undefined, {
        status,
        data,
    } as AxiosResponse);

const notOwned = () =>
    refusal(403, { error: 'This instance belongs to another session.', reason: 'instance_not_owned' });

const malformed = () =>
    refusal(400, {
        error: 'instanceId must be 1 to 64 letters, digits, hyphens or underscores.',
        reason: 'instance_id_malformed',
    });

const REFUSED_INSTANCES = [
    ['as another session', notOwned],
    ['as malformed', malformed],
] as const;

beforeEach(() => {
    sessionStorage.clear();
    sessionStorage.setItem('instanceId', 'stale');
    window.history.replaceState(null, '', '/operations?instanceId=stale&tab=1');
});

afterEach(() => window.history.replaceState(null, '', '/'));

describe('startOnFreshInstance', () => {
    it.each(REFUSED_INSTANCES)('drops an instance ID refused %s and reloads without it', (_label, refused) => {
        const reload = vi.fn();

        expect(startOnFreshInstance(refused(), reload, 1_000_000)).toBe(true);

        expect(sessionStorage.getItem('instanceId')).toBeNull();
        expect(reload).toHaveBeenCalledOnce();
        const url: URL = reload.mock.calls[0][0];
        expect(url.pathname).toBe('/operations');
        expect(url.searchParams.has('instanceId')).toBe(false);
        expect(url.searchParams.get('tab')).toBe('1');
    });

    it('ignores other refusals', () => {
        const reload = vi.fn();

        expect(startOnFreshInstance(refusal(403, { error: 'Endpoint not accessible' }), reload)).toBe(false);
        expect(startOnFreshInstance(refusal(500, { reason: 'instance_not_owned' }), reload)).toBe(false);
        expect(startOnFreshInstance(refusal(400, { error: 'Missing reportName' }), reload)).toBe(false);
        expect(startOnFreshInstance(refusal(400, { reason: 'instance_not_owned' }), reload)).toBe(false);
        expect(startOnFreshInstance(refusal(403, { reason: 'instance_id_malformed' }), reload)).toBe(false);
        expect(startOnFreshInstance(new Error('network'), reload)).toBe(false);

        expect(reload).not.toHaveBeenCalled();
        expect(sessionStorage.getItem('instanceId')).toBe('stale');
    });

    it('reloads at most once a minute, so a browser without cookies cannot loop', () => {
        const reload = vi.fn();

        expect(startOnFreshInstance(notOwned(), reload, 1_000_000)).toBe(true);
        expect(startOnFreshInstance(notOwned(), reload, 1_030_000)).toBe(false);
        expect(startOnFreshInstance(notOwned(), reload, 1_061_000)).toBe(true);

        expect(reload).toHaveBeenCalledTimes(2);
    });

    it('still drops the refused ID within the minute, so a manual reload starts afresh', () => {
        const reload = vi.fn();
        sessionStorage.setItem('freshInstanceAt', '1000000');

        expect(startOnFreshInstance(notOwned(), reload, 1_030_000)).toBe(false);

        expect(reload).not.toHaveBeenCalled();
        expect(sessionStorage.getItem('instanceId')).toBeNull();
        expect(new URL(window.location.href).searchParams.has('instanceId')).toBe(false);
    });

    it.each(REFUSED_INSTANCES)('runs on a request the app client sends that is refused %s', async (_label, refused) => {
        // Within the minute, so the refusal drops the ID without navigating the test page.
        sessionStorage.setItem('freshInstanceAt', String(Date.now()));

        await expect(
            axiosInstance.get('/api/instance', { adapter: () => Promise.reject(refused()) }),
        ).rejects.toBeInstanceOf(AxiosError);

        expect(sessionStorage.getItem('instanceId')).toBeNull();
    });
});
