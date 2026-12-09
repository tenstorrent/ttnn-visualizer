// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

// Same as _HOSTED_DEFAULT_MAX_CONTENT_LENGTH in settings.py; test_server_config_frontend_parity.py
// reads this as a product of integers, so keep it in that form.
export const HOSTED_DEFAULT_MAX_CONTENT_LENGTH = 1 * 1024 * 1024 * 1024;

export interface ServerConfig {
    SERVER_MODE?: boolean;
    BASE_PATH?: string;
    MAX_CONTENT_LENGTH?: number | null;
    // Whether TT_METAL_HOME is set, never its value: the page shell reaches every hosted visitor.
    // Required so tsc catches a getServerConfig branch dropping it, which would turn direct-report mode off.
    TT_METAL_HOME_SET: boolean;
    REPORT_DATA_DIRECTORY?: string;
    USERNAME?: string;
    // Named for the state, matching DefaultConfig.USAGE_RECORDING_ACTIVE: the backend's
    // own variable is the opposite polarity, so a name borrowed from it would read true
    // when recording is off.
    USAGE_RECORDING_ACTIVE?: boolean;
    SSH_DEFAULT_PORT: number;
    SSH_DEFAULT_MEMORY_REPORT_PATH: string;
    SSH_DEFAULT_PERFORMANCE_PATH: string;
}
