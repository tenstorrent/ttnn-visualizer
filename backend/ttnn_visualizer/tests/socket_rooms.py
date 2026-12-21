# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Read Socket.IO room membership from the server's own manager.

Room membership decides who receives an instance's events, and only the manager
holds it, so socket tests assert on it here rather than on a copy of their own.
A module rather than helpers in ``conftest.py``, for the reason
``event_log_readers.py`` gives.
"""

from ttnn_visualizer.extensions import socketio

_DEFAULT_NAMESPACE = "/"


def socket_sid(client) -> str | None:
    """The server-side sid of a Socket.IO test client on the default namespace."""
    return socketio.server.manager.sid_from_eio_sid(client.eio_sid, _DEFAULT_NAMESPACE)


def room_sids(room: str) -> set[str]:
    """Every sid in a room on the default namespace."""
    return {
        sid
        for sid, _ in socketio.server.manager.get_participants(_DEFAULT_NAMESPACE, room)
    }
