from __future__ import annotations

import base64
import re
from collections import deque
from typing import Any, NamedTuple, cast

import yaml
from yaml.emitter import Emitter
from yaml.events import (
    AliasEvent,
    CollectionStartEvent,
    MappingEndEvent,
    MappingStartEvent,
    ScalarEvent,
    SequenceEndEvent,
    SequenceStartEvent,
)
from yaml.serializer import Serializer

COMMENT_PLACEMENT_BEFORE = "before"
COMMENT_PLACEMENT_INLINE = "inline"

yaml_value_comment_annotation_re = re.compile(r"^__yq_comment_(?P<placement>before|inline)_(?P<key>.+)__$")
yaml_item_comment_annotation_re = re.compile(
    r"^__yq_comment_(?P<placement>before|inline)_(?P<key>\d+)_(?P<value>.+)__$"
)


class YamlComment(NamedTuple):
    value: str
    line: int


def encode_comment(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def decode_comment(value: str) -> str:
    value += "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value.encode()).decode()


def make_mapping_comment_key(placement: str, key: str) -> str:
    return f"__yq_comment_{placement}_{key}__"


def make_sequence_comment_annotation(placement: str, index: int, value: str) -> str:
    return f"__yq_comment_{placement}_{index}_{encode_comment(value)}__"


def normalize_comment_values(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def consume_comments_before_node(loader: CommentPreservingLoader, anchor_node: Any) -> list[str]:
    result = []
    comments = loader.yaml_comments_before
    # Claim leading comments before constructing children. Aliases can revisit
    # earlier source lines; already attached comments must not be consumed again.
    while comments and comments[0].line < anchor_node.start_mark.line:
        result.append(comments.popleft().value)
    return result


def consume_comments_for_node(
    loader: CommentPreservingLoader,
    anchor_node: Any,
    value_node: Any | None = None,
    *,
    before_comments: list[str] | None = None,
) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {
        COMMENT_PLACEMENT_BEFORE: (
            consume_comments_before_node(loader, anchor_node) if before_comments is None else before_comments
        ),
        COMMENT_PLACEMENT_INLINE: [],
    }
    if not loader.yaml_comments_inline:
        return result

    inline_lines = {anchor_node.end_mark.line}
    if value_node is not None:
        inline_lines.add(value_node.end_mark.line)
    enclosing_nodes = loader.constructing_nodes
    for line in sorted(inline_lines):
        if line not in loader.yaml_comments_inline:
            continue
        comment_index = loader.yaml_comment_inline_indices[line]
        own_end = -1
        for candidate in (anchor_node, value_node):
            if candidate is not None and candidate.end_mark.line == line:
                bound = candidate.end_mark.index
                if bound < comment_index and bound > own_end:
                    own_end = bound
        if own_end < 0:
            continue
        best_end = own_end
        for enclosing in enclosing_nodes:
            if enclosing.end_mark.line == line:
                end = enclosing.end_mark.index
                if best_end < end < comment_index:
                    best_end = end
        if own_end == best_end:
            loader.yaml_comment_inline_indices.pop(line, None)
            result[COMMENT_PLACEMENT_INLINE].append(loader.yaml_comments_inline.pop(line))

    return result


class CommentPreservingLoader(yaml.SafeLoader):
    def __init__(self, stream: Any) -> None:
        self.yaml_comments_before: deque[YamlComment] = deque()
        self.yaml_comments_inline: dict[int, str] = {}
        self.yaml_comment_inline_indices: dict[int, int] = {}
        self.constructing_nodes: list[Any] = []
        self.yaml_document_constructed = False
        super().__init__(stream)

    def construct_object(self, node: Any, deep: bool = False) -> Any:
        self.constructing_nodes.append(node)
        try:
            return super().construct_object(node, deep=deep)
        finally:
            self.constructing_nodes.pop()

    def parse_document_start(self) -> Any:
        # yq constructs each document before advancing to the next one. Clear
        # its comments before the parser scans the next document's leading comments.
        if self.yaml_document_constructed:
            self.yaml_comments_before.clear()
            self.yaml_comments_inline.clear()
            self.yaml_comment_inline_indices.clear()
            self.yaml_document_constructed = False
        return super().parse_document_start()

    def construct_document(self, node: Any) -> Any:
        document = super().construct_document(node)
        self.yaml_document_constructed = True
        return document

    def scan_to_next_token(self) -> None:
        if self.index == 0 and self.peek() == "\ufeff":
            self.forward()
        found = False
        while not found:
            while self.peek() == " ":
                self.forward()
            if self.peek() == "#":
                mark = self.get_mark()
                inline = not self.allow_simple_key
                self.forward()
                chunks = []
                while self.peek() not in "\0\r\n\x85\u2028\u2029":
                    chunks.append(self.peek())
                    self.forward()
                value = "".join(chunks)
                if inline:
                    self.yaml_comments_inline[mark.line] = value
                    self.yaml_comment_inline_indices[mark.line] = mark.index
                else:
                    self.yaml_comments_before.append(YamlComment(value=value, line=mark.line))
            if self.scan_line_break():
                if not self.flow_level:
                    self.allow_simple_key = True
            else:
                found = True


class CommentPreservingDumperMixin(Emitter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._flow_inline_comments: dict[int, list[str]] = {}
        super().__init__(*args, **kwargs)

    def serialize_node(self, node: Any, parent: Any, index: Any) -> None:
        before = node.yaml_comment_before if hasattr(node, "yaml_comment_before") else None
        inline = node.yaml_comment_inline if hasattr(node, "yaml_comment_inline") else None
        if not (before or inline):
            Serializer.serialize_node(cast(Serializer, self), node, parent, index)
            return

        dumper = cast(Any, self)
        original_emit = dumper.emit

        def emit_with_comments(event: Any) -> None:
            if isinstance(event, (AliasEvent, CollectionStartEvent, ScalarEvent)):
                comment_event = cast(Any, event)
                if before:
                    comment_event.yaml_comment_before = before
                if inline:
                    comment_event.yaml_comment_inline = inline
                dumper.emit = original_emit
            original_emit(event)

        dumper.emit = emit_with_comments
        try:
            Serializer.serialize_node(cast(Serializer, self), node, parent, index)
        finally:
            dumper.emit = original_emit

    def _is_flow_collection_start(self) -> bool:
        if not isinstance(self.event, (SequenceStartEvent, MappingStartEvent)):
            return False
        if self.flow_level or self.canonical or self.event.flow_style:
            return True
        if isinstance(self.event, SequenceStartEvent):
            return self.check_empty_sequence()
        return self.check_empty_mapping()

    def expect_node(
        self, root: bool = False, sequence: bool = False, mapping: bool = False, simple_key: bool = False
    ) -> Any:
        if not (root or simple_key) and isinstance(self.event, CollectionStartEvent):
            if hasattr(self.event, "yaml_comment_inline"):
                inline = cast(Any, self.event).yaml_comment_inline
                if self._is_flow_collection_start():
                    self._flow_inline_comments[self.flow_level] = inline
                else:
                    self.write_inline_comments(inline)
        return Emitter.expect_node(self, root=root, sequence=sequence, mapping=mapping, simple_key=simple_key)

    def expect_block_mapping_key(self, first: bool = False) -> Any:
        if not first and isinstance(self.event, MappingEndEvent):
            return Emitter.expect_block_mapping_key(self, first=first)
        if self.event is not None and hasattr(self.event, "yaml_comment_before"):
            self.write_comments_before(self.event.yaml_comment_before)
        return Emitter.expect_block_mapping_key(self, first=first)

    def expect_block_sequence_item(self, first: bool = False) -> Any:
        if not first and isinstance(self.event, SequenceEndEvent):
            return Emitter.expect_block_sequence_item(self, first=first)
        if self.event is not None and hasattr(self.event, "yaml_comment_before"):
            self.write_comments_before(self.event.yaml_comment_before)
        return Emitter.expect_block_sequence_item(self, first=first)

    def process_scalar(self) -> None:
        Emitter.process_scalar(self)
        if self.event is not None and hasattr(self.event, "yaml_comment_inline"):
            self.write_inline_comments(self.event.yaml_comment_inline)

    def write_comments_before(self, comments: list[str] | None) -> None:
        for comment in comments or []:
            self.write_indent()
            self.write_comment(comment)
            self.write_line_break()

    def write_indicator(
        self, indicator: str, need_whitespace: bool, whitespace: bool = False, indention: bool = False
    ) -> None:
        Emitter.write_indicator(self, indicator, need_whitespace, whitespace=whitespace, indention=indention)
        if indicator in ("]", "}") and self.flow_level in self._flow_inline_comments:
            comments = self._flow_inline_comments.pop(self.flow_level)
            self.write_inline_comments(comments)

    def write_inline_comments(self, comments: list[str] | None) -> None:
        if not comments:
            return
        self.write_comment(comments[0])
        for comment in comments[1:]:
            self.write_line_break()
            self.write_indent()
            self.write_comment(comment)
        if self.flow_level:
            self.write_line_break()

    def write_comment(self, comment: str) -> None:
        emitter = cast(Any, self)
        data: Any = "#" + comment
        if emitter.column and not emitter.whitespace:
            data = " " + data
        emitter.whitespace = False
        emitter.indention = False
        emitter.column += len(data)
        emitter.open_ended = False
        if emitter.encoding:
            data = data.encode(emitter.encoding)
        emitter.stream.write(data)
