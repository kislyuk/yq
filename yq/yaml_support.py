from __future__ import annotations

import base64
import re
from collections import deque
from typing import Any, NamedTuple, cast

import yaml
from yaml.emitter import Emitter
from yaml.events import NodeEvent
from yaml.nodes import CollectionNode
from yaml.serializer import Serializer

COMMENT_PLACEMENT_BEFORE = "before"
COMMENT_PLACEMENT_INLINE = "inline"

yaml_value_comment_annotation_re = re.compile(r"^__yq_comment_(?P<placement>before|inline)_(?P<key>.+)__$")
yaml_item_comment_annotation_re = re.compile(
    r"^__yq_comment_(?P<placement>before|inline)_(?P<key>\d+)_(?P<value>.*)__$"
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


def consume_comments_before(loader: CommentPreservingLoader, line: int) -> list[str]:
    result = []
    comments = loader.yaml_comments_before
    # Claim leading comments before constructing children. Aliases can revisit
    # earlier source lines; already attached comments must not be consumed again.
    while comments and comments[0].line < line:
        result.append(comments.popleft().value)
    return result


def consume_comments_for_node(
    loader: CommentPreservingLoader,
    anchor_node: Any,
    value_node: Any | None = None,
    *,
    before_comments: list[str] | None = None,
    parent: Any = None,
    index: int = 0,
) -> dict[str, list[str]]:
    if before_comments is None:
        before_comments = consume_comments_before(loader, anchor_node.start_mark.line)
    inline: list[str] = []
    # A comment just before a closing bracket has no following entry to claim it.
    node = value_node or anchor_node
    if loader.yaml_comments_before and isinstance(node, CollectionNode) and node.flow_style:
        inline = consume_comments_before(loader, node.end_mark.line)
    result = {COMMENT_PLACEMENT_BEFORE: before_comments, COMMENT_PLACEMENT_INLINE: inline}
    if not loader.yaml_comments_inline:
        return result

    inline_lines = {anchor_node.end_mark.line}
    if value_node is not None:
        inline_lines.add(value_node.end_mark.line)
    if parent and parent.flow_style:
        # A sibling or closing delimiter on the same line precedes any comment.
        inline_lines.discard(parent.end_mark.line)
        if inline_lines and index + 1 < len(parent.value):
            sibling = parent.value[index + 1]
            inline_lines.discard((sibling[0] if value_node is not None else sibling).start_mark.line)
    for line in sorted(inline_lines):
        comment = loader.yaml_comments_inline.pop(line, None)
        if comment is not None:
            inline.append(comment)

    return result


class CommentPreservingLoader(yaml.SafeLoader):
    def __init__(self, stream: Any) -> None:
        self.yaml_comments_before: deque[YamlComment] = deque()
        self.yaml_comments_inline: dict[int, str] = {}
        self.yaml_document_constructed = False
        super().__init__(stream)

    def parse_document_start(self) -> Any:
        # yq constructs each document before advancing to the next one. Clear
        # its comments before the parser scans the next document's leading comments.
        if self.yaml_document_constructed:
            self.yaml_comments_before.clear()
            self.yaml_comments_inline.clear()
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
                else:
                    self.yaml_comments_before.append(YamlComment(value=value, line=mark.line))
            if self.scan_line_break():
                if not self.flow_level:
                    self.allow_simple_key = True
            else:
                found = True


class CommentPreservingDumperMixin(Emitter):
    def serialize_node(self, node: Any, parent: Any, index: Any) -> None:
        before = node.yaml_comment_before if hasattr(node, "yaml_comment_before") else None
        inline = node.yaml_comment_inline if hasattr(node, "yaml_comment_inline") else None
        if not (before or inline):
            Serializer.serialize_node(cast(Serializer, self), node, parent, index)
            return

        # Serialize flow collections (including empty ones) before their trailing comment.
        trailing = isinstance(node, CollectionNode) and (node.flow_style or not node.value)
        dumper = cast(Any, self)
        original_emit = dumper.emit

        def emit_with_comments(event: Any) -> None:
            if isinstance(event, NodeEvent):
                comment_event = cast(Any, event)
                if before:
                    comment_event.yaml_comment_before = before
                if inline and not trailing:
                    comment_event.yaml_comment_inline = inline
                dumper.emit = original_emit
            original_emit(event)

        if before or not trailing:
            dumper.emit = emit_with_comments
        try:
            Serializer.serialize_node(cast(Serializer, self), node, parent, index)
        finally:
            dumper.emit = original_emit
        if trailing and inline:
            self.write_inline_comments(inline)

    def expect_node(
        self, root: bool = False, sequence: bool = False, mapping: bool = False, simple_key: bool = False
    ) -> None:
        if self.flow_level and self.event is not None and hasattr(self.event, "yaml_comment_before"):
            self.write_inline_comments(self.event.yaml_comment_before)
        Emitter.expect_node(self, root=root, sequence=sequence, mapping=mapping, simple_key=simple_key)
        if self.event is not None and hasattr(self.event, "yaml_comment_inline"):
            self.write_inline_comments(self.event.yaml_comment_inline)

    def expect_block_mapping_key(self, first: bool = False) -> Any:
        if self.event is not None and hasattr(self.event, "yaml_comment_before"):
            self.write_comments_before(self.event.yaml_comment_before)
        return Emitter.expect_block_mapping_key(self, first=first)

    def expect_block_sequence_item(self, first: bool = False) -> Any:
        if self.event is not None and hasattr(self.event, "yaml_comment_before"):
            self.write_comments_before(self.event.yaml_comment_before)
        return Emitter.expect_block_sequence_item(self, first=first)

    def write_comments_before(self, comments: list[str] | None) -> None:
        for comment in comments or []:
            self.write_indent()
            self.write_indicator("#" + comment, need_whitespace=True)
            self.write_line_break()

    def write_inline_comments(self, comments: list[str]) -> None:
        for i, comment in enumerate(comments):
            if i or (self.flow_level and self.whitespace):
                self.write_indent()
            self.write_indicator("#" + comment, need_whitespace=True)
        if self.flow_level:
            self.write_indent()
