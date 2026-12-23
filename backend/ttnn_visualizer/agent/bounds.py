# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The bounds the tool surface enforces: result caps, the choices an argument takes,
how much captured graph a tool reads at once, and how much text an answer carries.

Shared rather than declared per module: `server` quotes the caps to an agent in every
limit schema, so a second copy would eventually promise one cap and enforce another.
#2012 The graph guard is shared because the link and the failure tools read the same
column. The text cuts are shared so that an op code is cut the same way wherever a tool
shows one, as are the other texts that go through them. #2208

A report's text is untrusted, and a tool can show any of it: a name, a tensor's shape,
a stack frame, an error's type, a library's message quoting a cell. So no tool is
trusted to have cut what it shows. `bounded_answer` cuts every text of every answer
as it leaves `server`, whichever tool wrote it: at `MAX_ANSWER_FIELD_CHARS` unless
the field is one of `LONG_ANSWER_FIELDS`, ends `_note`, or is a core range. A tool that cuts a field shorter, tells two
cut names apart by a digest, or leaves a name out, still does; this is
the floor under all of them, and it changes nothing in an answer a real capture gives.
`MAX_ANSWER_BYTES` is the backstop behind it, for many cut texts at once: an answer
past it is refused whole, never cut mid-structure, and `MAX_REFUSAL_CHARS` cuts a
refusal, which is plain text. #2290

A bound that leaves out or refuses a name counts its `answer_size`, the bytes an
answer's budget counts. #2255 Those are the answer's bytes: the stdio wrapper writes
non-ASCII as escapes, so a name can take up to three times as many on the wire.
"""

import hashlib
import json
from functools import lru_cache
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

if TYPE_CHECKING:
    from ttnn_visualizer.queries import DatabaseQueries

T = TypeVar("T")

DEFAULT_LIMIT = 10
MAX_LIMIT = 100
# Rows with every `include` group run to about 3 KB each, so 100 of them would pass
# a client's MCP output cap; 25 stay under Claude Code's 25k tokens.
MAX_DETAILED_LIMIT = 25

# An op code past this is the capture's text, not tt-perf-report's: the longest a tool
# shows across 67 local captures is a signpost's 91 characters. #2208
MAX_OP_CODE_CHARS = 256
# 64 bits: a chance match between two texts cut alike is vanishingly unlikely, and a crafted
# one fools only the display, since groups are kept by the whole text.
CUT_DIGEST_CHARS = 16
# An operation's name is cut here wherever a tool shows one.
MAX_OPERATION_NAME_CHARS = 100
# Enough for any number or handle list an agent means to pass.
MAX_ECHOED_CHARS = 64
# Ids bound in one read, inside SQLite's oldest bound of 999 parameters.
IDS_PER_READ = 500

# Any text of an answer, unless its field is named below. The longest a real capture
# gives outside those fields is a 131-character kernel path, across the demo reports.
MAX_ANSWER_FIELD_CHARS = 512
# The fields that hold prose or a long value: what the server writes itself (the
# longest note is 2,384 characters), and the report texts a tool already cuts to its
# own, longer bound. A tool's own cut stays the tighter one where it has one. A field
# whose name ends `_note` is one of these without being listed.
MAX_LONG_ANSWER_FIELD_CHARS = 4096
LONG_ANSWER_FIELDS = frozenset(
    {
        "advice",
        "caveat",
        "detail",
        "error_message",
        "grouping",
        "note",
        "performance_csv_problem",
        "projection",
        "reason",
        "signature",
        "signposts_problem",
        "stack_trace",
        "value",
    }
)
# A failed allocation's core range, which `failures` lists whole up to here, past any
# real message (14,248 characters at most across 141 captures); a crafted one is cut.
# Declared once, here: `failures` cuts at it and `bounded_answer` must not cut lower.
MAX_CORE_RANGE_ANSWER_CHARS = 32_768
CORE_RANGE_ANSWER_FIELDS = frozenset({"core_range", "core_range_set"})
# A caveat or a refusal names at most this many of a report's ids, such as its devices
# or sub-devices, and counts the rest: tt-metal's managers hold a handful.
MAX_NAMED_IDS = 8
# What the caller named or the server built, never the report's text: a cut path or
# link would name another file or open nothing.
UNCUT_ANSWER_FIELDS = frozenset(
    {
        "app_link",
        "app_link_template",
        "memory_report_path",
        "npe_path",
        "performance_path",
        "profiler_path",
    }
)
# A key the report names, such as a RISC or a counter label. The longest a tool admits
# is a 256-byte zone name.
MAX_ANSWER_KEY_CHARS = 256
# An answer's bytes as `answer_size` counts them. The largest a demo report gives is
# 58 KB, and 100 errors cut to their bounds about 230 KB; past this the report holds
# text no capture writes, and the answer is refused rather than cut mid-structure.
MAX_ANSWER_BYTES = 500_000
# A refusal is plain text, so it is cut. The longest the server writes lists 20
# signpost names of up to 256 bytes each.
MAX_REFUSAL_CHARS = 16_384
# A library's message in a failure the server did not expect, which can quote a cell.
MAX_UNEXPECTED_ERROR_CHARS = 512


# The captured graph a tool will read in one go, in bytes. The largest real total across
# 85 local captures is 55.6 MB, so this refuses a pathological file, never a real one.
MAX_CAPTURED_GRAPH_BYTES = 1 << 30


class GraphTooLargeError(ValueError):
    """More captured graph than a tool will hold in memory to read."""


def ensure_graph_readable(
    queries: "DatabaseQueries", filters: Optional[Dict[str, Any]], reader: str
) -> None:
    """Refuse a read of more captured graph than `MAX_CAPTURED_GRAPH_BYTES`.

    `filters` must be the ones the read will use: `query_device_operations` loads
    every graph they match at once. `reader` names what would read it, for the
    refusal.
    """
    graph_size = queries.query_captured_graph_extent(filters).total
    if graph_size > MAX_CAPTURED_GRAPH_BYTES:
        raise GraphTooLargeError(
            f"this capture holds {graph_size:,} bytes of captured graph, past "
            f"the {MAX_CAPTURED_GRAPH_BYTES:,} {reader} will read"
        )


def bounded(limit: Optional[int], maximum: int = MAX_LIMIT) -> int:
    """Clamp a caller's limit into [1, maximum], defaulting when unset.

    A non-numeric limit is refused by name: a bare `int()` failure reaches the
    agent as `invalid literal for int() with base 10: 'abc'`, which does not say
    which argument it is about.
    """
    if limit is None:
        return min(DEFAULT_LIMIT, maximum)
    try:
        requested = int(limit)
    except (TypeError, ValueError):
        raise ValueError(f"limit must be a whole number, not {limit!r}") from None
    return max(1, min(requested, maximum))


def parsed_offset(offset: Optional[int]) -> int:
    """Where a page starts in a ranking, 0 unless given. A page past the end is
    `page_of`'s to clamp, since only the ranking knows its length.

    A fraction or a boolean is refused rather than read as the whole number `int()`
    makes of it, so an agent is never handed a page it did not ask for.
    """
    if offset is None:
        return 0
    if isinstance(offset, bool) or (
        isinstance(offset, float) and not float(offset).is_integer()
    ):
        raise ValueError(f"offset must be a whole number, not {echoed(offset)}")
    try:
        start = int(offset)
    except (TypeError, ValueError):
        raise ValueError(
            f"offset must be a whole number, not {echoed(offset)}"
        ) from None
    if start < 0:
        raise ValueError(f"offset must be 0 or more, not {echoed(offset)}")
    return start


def page_of(
    ranking: Sequence[T], start: int, count: int
) -> Tuple[int, List[T], Optional[int]]:
    """The page of `ranking` from `start`, a `parsed_offset`, with at most `count`
    entries: where it starts, its entries and the next page's offset, None on the
    last. An offset past the end starts at the end, so the page is empty and says
    where."""
    start = min(start, len(ranking))
    page = list(ranking[start : start + count])
    end = start + len(page)
    return start, page, end if end < len(ranking) else None


def cut_text(
    field: str, text: object, limit: int, digest: bool = False
) -> Dict[str, object]:
    """`text` under `field`, cut at `limit` characters with its full length, and with
    `digest` a digest of the whole, since two texts can share a cut and a length. A
    BLOB a report keeps where text belongs is cut by its bytes."""
    if not isinstance(text, (str, bytes)) or len(text) <= limit:
        return {field: text}
    fields: Dict[str, object] = {
        field: text[:limit],
        f"{field}_full_length": len(text),
    }
    if digest:
        fields[f"{field}_digest"] = short_digest(text)
    return fields


def short_digest(text: Union[str, bytes]) -> str:
    """The first `CUT_DIGEST_CHARS` hex digits of `text`'s SHA-256; a BLOB's bytes."""
    # A lone surrogate is hashed as written rather than failing the answer.
    encoded = text.encode("utf-8", "surrogatepass") if isinstance(text, str) else text
    return hashlib.sha256(encoded).hexdigest()[:CUT_DIGEST_CHARS]


def cut_op_code(field: str, op_code: object) -> Dict[str, object]:
    """An op code as every tool shows one: past `MAX_OP_CODE_CHARS`, cut and told apart
    by its digest from another cut alike."""
    return cut_text(field, op_code, MAX_OP_CODE_CHARS, digest=True)


def cut_operation_name(field: str, name: object) -> Dict[str, object]:
    """An operation's name where a tool groups by it: past `MAX_OPERATION_NAME_CHARS`,
    cut and told apart by its digest from another cut alike."""
    return cut_text(field, name, MAX_OPERATION_NAME_CHARS, digest=True)


def shown_op_code(op_code: object) -> str:
    """An op code as a refusal quotes it: cut before it is quoted, so the cut and the
    length it gives are the code's own."""
    if isinstance(op_code, str) and len(op_code) > MAX_OP_CODE_CHARS:
        return f"{op_code[:MAX_OP_CODE_CHARS]!r}... ({len(op_code)} characters)"
    return repr(op_code)


def shown_in_text(text: str, limit: int) -> str:
    """`text` for a sentence: past `limit` characters, cut and said to be."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... ({len(text)} characters)"


def _field_limit(field: str) -> int:
    """How many characters the text under `field` keeps."""
    if field in CORE_RANGE_ANSWER_FIELDS:
        return MAX_CORE_RANGE_ANSWER_CHARS
    if field in LONG_ANSWER_FIELDS or field.endswith("_note"):
        return MAX_LONG_ANSWER_FIELD_CHARS
    return MAX_ANSWER_FIELD_CHARS


def _bounded_key(key: Any) -> Any:
    if not isinstance(key, str) or len(key) <= MAX_ANSWER_KEY_CHARS:
        return key
    # The digest keeps two keys cut alike apart, so neither's value is lost.
    return f"{key[:MAX_ANSWER_KEY_CHARS]}...#{short_digest(key)}"


def _as_shown(value: object) -> object:
    """A value as the answer's JSON writes it: `bytes` as the text `default=str`
    gives, which is up to four characters a byte, so it is that text that is cut."""
    return str(value) if isinstance(value, (bytes, bytearray)) else value


class _Budget:
    """What an answer has cost so far, counted as it is bounded, so one with many
    short texts is refused before it is copied and serialised whole. Counted in
    characters, with a few for each key and item: a floor under the bytes it will
    take, which `require_answer_fits` counts exactly once it is written."""

    # A number, a null, a separator or a pair of quotes, as JSON writes them.
    SCALAR_CHARS = 8

    def __init__(self, tool: str) -> None:
        self.tool = tool
        self.spent = 0

    def spend(self, chars: int) -> None:
        self.spent += chars
        if self.spent > MAX_ANSWER_BYTES:
            raise AnswerTooLargeError(
                _too_large(self.tool, f"more than {MAX_ANSWER_BYTES:,}")
            )


def _bounded_value(field: str, value: object, limit: int, budget: _Budget) -> object:
    if isinstance(value, dict):
        return _bounded(value, False, budget)
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_bounded_value(field, item, limit, budget) for item in value]
    value = _as_shown(value)
    if isinstance(value, str):
        shown = shown_in_text(value, limit)
        budget.spend(len(shown) + 3)
        return shown
    budget.spend(_Budget.SCALAR_CHARS)
    return value


def bounded_answer(payload: Dict[str, Any], tool: str = "this tool") -> Dict[str, Any]:
    """`payload` with every text in it cut to its field's bound, at any depth: see the
    module docstring. A text directly under a field is cut as `cut_text` cuts one,
    with its full length beside it; one in a list under a field is cut where it
    stands and says its length, since a list has no place beside an item. A cut a
    tool made itself is left as it made it.

    `AnswerTooLargeError`, naming `tool`, as soon as what it has kept passes
    `MAX_ANSWER_BYTES`, rather than once the whole has been copied."""
    return _bounded(payload, True, _Budget(tool))


def _bounded(payload: Dict[str, Any], root: bool, budget: _Budget) -> Dict[str, Any]:
    bounded: Dict[Any, Any] = {}
    for key, value in payload.items():
        field = _bounded_key(key)
        budget.spend(len(field) + 4 if isinstance(field, str) else _Budget.SCALAR_CHARS)
        name = key if isinstance(key, str) else ""
        value = _as_shown(value)
        # Only where the server puts them, and only a text: deeper down, the same
        # name can be a key the report chose.
        if root and name in UNCUT_ANSWER_FIELDS and isinstance(value, str):
            budget.spend(len(value) + 3)
            bounded[field] = value
            continue
        limit = _field_limit(name)
        if isinstance(value, str):
            cut = cut_text(name, value, limit)
            bounded[field] = cut.pop(name)
            budget.spend(len(bounded[field]) + 3)
            # A tool's own count of what it cut is not overwritten by a second cut's.
            # Beside the field as it is returned: a key cut above is not put back
            # whole in the name of its full length.
            bounded.update(
                {
                    f"{field}{k[len(name):]}": v
                    for k, v in cut.items()
                    if k not in payload
                }
            )
        else:
            bounded[field] = _bounded_value(name, value, limit, budget)
    return bounded


def named_numbers(values: Iterable[object], limit: int = MAX_NAMED_IDS) -> str:
    """The whole numbers among `values` for one of the server's own sentences, in
    order: at most `limit` named, and the rest of `values` counted.

    For ids a report supplies, such as its devices. A database column holds whatever
    it was given, and a caveat is the sentence an agent is told to read before
    acting: joined whole, a crafted column writes what it likes there.
    """
    distinct = set(values)
    numbers = sorted(
        value
        for value in distinct
        if isinstance(value, int) and not isinstance(value, bool)
    )
    named = numbers[:limit]
    unnamed = len(distinct) - len(named)
    if not named:
        return "none with a whole number for an id, so none is named"
    listed = ", ".join(str(number) for number in named)
    return listed + (f" and {unnamed} more" if unnamed else "")


def shown_refusal(message: str) -> str:
    """A refusal as the agent reads it, cut at `MAX_REFUSAL_CHARS`."""
    return shown_in_text(message, MAX_REFUSAL_CHARS)


def shown_unexpected_error(error: BaseException) -> str:
    """What an error the server did not expect says, cut: it may quote the report."""
    return shown_in_text(str(error), MAX_UNEXPECTED_ERROR_CHARS)


class AnswerTooLargeError(ValueError):
    """An answer past `MAX_ANSWER_BYTES`, refused whole."""


def require_answer_fits(tool: str, size: int) -> None:
    """Refuse an answer of `size` bytes past `MAX_ANSWER_BYTES`, saying what to ask
    instead."""
    if size > MAX_ANSWER_BYTES:
        raise AnswerTooLargeError(_too_large(tool, f"{size:,}"))


def _too_large(tool: str, size: str) -> str:
    return (
        f"{tool}'s answer is {size} bytes, past the {MAX_ANSWER_BYTES:,} a "
        "tool returns, so none of it is returned: this report holds far more "
        "text than a capture writes. Ask for less: a lower limit, fewer include "
        "groups, or a narrower signpost range"
    )


def echoed(value: object) -> str:
    """`value` as a refusal names it, cut so an argument cannot fill the answer."""
    return shown_in_text(repr(value), MAX_ECHOED_CHARS)


def answer_size(name: str) -> int:
    """The bytes a name takes in an answer: UTF-8, with JSON's escapes and the wire's
    escape of a lone surrogate, so a control character is six and a wide one four."""
    encoded = json.dumps(name, ensure_ascii=False).encode("utf-8", "backslashreplace")
    return len(encoded) - 2


def name_fits(name: str, limit: int) -> bool:
    """Whether a name takes at most `limit` bytes of an answer; one longer than that in
    characters never does, so it is not encoded."""
    return len(name) <= limit and _encoded_fits(name, limit)


# So a name a trace repeats on every row, kept or left out, is encoded once; only names
# within a bound in characters reach it, so its entries stay small.
@lru_cache(maxsize=1024)
def _encoded_fits(name: str, limit: int) -> bool:
    return answer_size(name) <= limit


def require_name_fits(label: str, kind: str, name: str, limit: int) -> None:
    """Refuse the argument `label`, naming a `kind`, when it is past `limit` bytes."""
    if not name_fits(name, limit):
        raise ValueError(
            f"{label} is {answer_size(name)} bytes as an answer writes it; a {kind} "
            f"name is at most {limit} bytes"
        )


def normalised_choice(value: Optional[str]) -> Optional[str]:
    """A choice as `require_choice` compares it: trimmed and upper-cased, None if blank."""
    return (value.strip().upper() or None) if isinstance(value, str) else value


def require_choice(kind: str, value: str, allowed: Iterable[str]) -> None:
    """Refuse `value` unless it is one of `allowed`, naming every choice."""
    if value not in allowed:
        raise ValueError(
            f"unknown {kind} {value!r}; expected one of {', '.join(sorted(allowed))}"
        )


__all__ = [
    "AnswerTooLargeError",
    "CUT_DIGEST_CHARS",
    "DEFAULT_LIMIT",
    "GraphTooLargeError",
    "LONG_ANSWER_FIELDS",
    "MAX_ANSWER_BYTES",
    "MAX_ANSWER_FIELD_CHARS",
    "MAX_ANSWER_KEY_CHARS",
    "CORE_RANGE_ANSWER_FIELDS",
    "MAX_CAPTURED_GRAPH_BYTES",
    "MAX_CORE_RANGE_ANSWER_CHARS",
    "MAX_NAMED_IDS",
    "MAX_LONG_ANSWER_FIELD_CHARS",
    "MAX_DETAILED_LIMIT",
    "MAX_ECHOED_CHARS",
    "MAX_LIMIT",
    "MAX_OPERATION_NAME_CHARS",
    "MAX_OP_CODE_CHARS",
    "MAX_REFUSAL_CHARS",
    "MAX_UNEXPECTED_ERROR_CHARS",
    "UNCUT_ANSWER_FIELDS",
    "answer_size",
    "bounded",
    "bounded_answer",
    "cut_op_code",
    "cut_operation_name",
    "cut_text",
    "echoed",
    "ensure_graph_readable",
    "name_fits",
    "normalised_choice",
    "page_of",
    "parsed_offset",
    "require_answer_fits",
    "require_choice",
    "require_name_fits",
    "short_digest",
    "named_numbers",
    "shown_in_text",
    "shown_op_code",
    "shown_refusal",
    "shown_unexpected_error",
]
