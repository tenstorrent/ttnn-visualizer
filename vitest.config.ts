// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { configDefaults, defineConfig, mergeConfig } from 'vitest/config';
import path from 'path';
import viteConfig from './vite.config.ts';

export default defineConfig((configEnv) =>
    mergeConfig(
        viteConfig(configEnv),
        defineConfig({
            test: {
                setupFiles: ['./vitest.setup.ts'],
                // `stack` runs after-hooks in reverse order of registration, so vitest.setup.ts's `afterAll`, which
                // clears timers the file left pending, runs after each spec's own. Pinned rather than left to
                // Vitest's default, which that ordering relies on.
                sequence: { hooks: 'stack' },
                environment: 'jsdom',
                // Setting `exclude` replaces Vitest's defaults, so keep them. Agent worktrees under
                // .claude/worktrees are full checkouts whose specs would otherwise run alongside ours.
                exclude: [...configDefaults.exclude, '.claude/worktrees/**'],
                server: {
                    deps: {
                        // react-plotly.js imports 'plotly.js/dist/plotly' without an extension, which Node's ESM resolver rejects
                        inline: ['react-plotly.js'],
                    },
                },
                deps: {
                    optimizer: {
                        web: {
                            include: ['vitest-canvas-mock'],
                        },
                    },
                },
                environmentOptions: {
                    jsdom: {
                        resources: 'usable',
                    },
                },
                alias: {
                    'styles/': `${path.resolve(import.meta.dirname, 'src/scss')}/`,
                    '@blueprintjs': path.resolve(import.meta.dirname, './node_modules/@blueprintjs'),
                },
            },
        }),
    ),
);
