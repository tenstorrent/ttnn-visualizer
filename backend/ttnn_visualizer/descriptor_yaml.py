# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""How this app parses the YAML descriptors that come with a memory report.

A cluster or mesh descriptor arrives with the report, so it is untrusted input like
the database beside it. Every read of one parses it here.
"""

from pathlib import Path
from typing import Any, List, Optional

import yaml
from ttnn_visualizer.capped_read import read_capped
from ttnn_visualizer.exceptions import DescriptorTooLarge

# Most a descriptor may hold under SERVER_MODE, which parses it inside a request: ten
# times the largest cluster descriptor seen, 24 KB. The parser is Python and manages
# 0.15 to 0.4 MB a second by what the text holds, so this is under two seconds of it.
MAX_HOSTED_DESCRIPTOR_BYTES = 256 * 1024
# Most characters a number may be written in. A chip's 64-bit id takes 20; PyYAML reads
# `1:1:1:...` as one base-60 integer, in time that grows with the square of its length.
_MAX_NUMBER_CHARACTERS = 64


class _DescriptorLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` without what lets a small descriptor cost a large parse or
    answer, or parse into what JSON cannot hold.

    An alias costs three bytes and stands for everything its anchor holds, so seven
    lines of them nested ("billion laughs", 340 bytes) parse in a millisecond into an
    object that is 39 MB once written out as JSON, and nine times that with each line
    added; a size cap alone does not stop it. Neither tt-umd nor TT-NN writes a
    descriptor with one.
    """

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise yaml.constructor.ConstructorError(
                None, None, "a descriptor may not hold an alias", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_short_number(self, node: yaml.ScalarNode) -> Any:
        if len(node.value) > _MAX_NUMBER_CHARACTERS:
            raise yaml.constructor.ConstructorError(
                None,
                None,
                "a descriptor may not hold a number so long",
                node.start_mark,
            )
        if node.tag.endswith(":int"):
            return self.construct_yaml_int(node)
        return self.construct_yaml_float(node)

    def refuse_node(self, node: yaml.Node) -> Any:
        raise yaml.constructor.ConstructorError(
            None, None, f"a descriptor may not hold a {node.tag}", node.start_mark
        )


for _number in ("int", "float"):
    _DescriptorLoader.add_constructor(
        f"tag:yaml.org,2002:{_number}", _DescriptorLoader.construct_short_number
    )
# Bytes and a set: `jsonify` has no way to write either.
for _unwritable in ("binary", "set"):
    _DescriptorLoader.add_constructor(
        f"tag:yaml.org,2002:{_unwritable}", _DescriptorLoader.refuse_node
    )


def _parsed(path: Path, max_bytes: Optional[int], load: Any) -> Any:
    """``load`` on the descriptor's text, with every way it fails to parse raised as a
    ``yaml.YAMLError``: text nested past the interpreter's depth is a
    ``RecursionError``, bytes that are not UTF-8 a ``ValueError``, a float too large
    an ``OverflowError``, and a scalar tagged as what it cannot be (``!!bool maybe``,
    ``!!timestamp x``) a ``LookupError`` or an ``AttributeError``. The traceback is
    dropped, PyYAML's own refusals' included: raised from inside its recursive
    composer, one is a frame for each level of nesting, a thousand a request."""
    data = read_capped(path, max_bytes, DescriptorTooLarge)
    try:
        return load(data.decode("utf-8"), Loader=_DescriptorLoader)
    except yaml.YAMLError as error:
        raise error.with_traceback(None) from None
    except (
        RecursionError,
        ValueError,
        OverflowError,
        LookupError,
        AttributeError,
    ) as error:
        raise yaml.YAMLError(
            f"the descriptor does not parse: {type(error).__name__}"
        ) from None


def load_descriptor(path: Path, max_bytes: Optional[int] = None) -> Any:
    """The one document of a descriptor; ``yaml.YAMLError`` for one that does not
    parse or holds what a descriptor may not, ``DescriptorTooLarge`` for one past
    ``max_bytes``."""
    return _parsed(path, max_bytes, yaml.load)


def load_descriptor_documents(path: Path, max_bytes: Optional[int] = None) -> List[Any]:
    """Every document of a descriptor, refused as ``load_descriptor`` refuses one."""
    return _parsed(
        path, max_bytes, lambda text, Loader: list(yaml.load_all(text, Loader=Loader))
    )
