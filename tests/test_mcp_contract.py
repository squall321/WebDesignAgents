# MCP 공통 계약(포털 docs/mcp-modernize/contract.md) 회귀 — 인자 설명·enum·경계·표지·이름
from __future__ import annotations

import asyncio

import pytest

from wdmcp.server import mcp

EXPECTED_TOOLS = 24


@pytest.fixture(scope="module")
def tools():
    return asyncio.run(mcp.list_tools())


def _branches(v: dict) -> list[dict]:
    """anyOf(Optional) 안쪽까지 펼친다 — null 가지는 뺀다."""
    if "anyOf" in v:
        return [b for b in v["anyOf"] if b.get("type") != "null"]
    return [v]


def test_every_argument_has_a_description(tools):
    """C2 — 인자 설명이 비면 모델이 값을 지어낸다. 2,000개 도구 속에서 그게 오답의 첫째 원인이다."""
    missing = [
        f"{t.name}.{k}"
        for t in tools
        for k, v in ((t.inputSchema or {}).get("properties") or {}).items()
        if not v.get("description")
    ]
    assert not missing, f"설명 없는 인자: {missing}"


def test_no_free_form_objects(tools):
    """C5 — 자유형 object 는 어떤 열쇠가 있는지 모델이 알 수 없다. $defs 모델로 둔다."""
    free = []
    for t in tools:
        for k, v in ((t.inputSchema or {}).get("properties") or {}).items():
            for b in _branches(v):
                if b.get("type") == "object" and not b.get("properties") and "$ref" not in b:
                    free.append(f"{t.name}.{k}")
                if b.get("type") == "array":
                    for ib in _branches(b.get("items") or {}):
                        if ib.get("type") == "object" and not ib.get("properties") \
                                and "$ref" not in ib:
                            free.append(f"{t.name}.{k}[]")
    assert not free, f"자유형 객체: {free}"


def test_every_tool_declares_read_or_write(tools):
    """C6 — 표지가 없으면 호출자가 읽기 도구를 쓰기로 막거나 그 반대를 한다."""
    assert len(tools) == EXPECTED_TOOLS
    bare = [t.name for t in tools if not t.annotations]
    assert not bare, f"표지 없는 도구: {bare}"
    unset = [t.name for t in tools if t.annotations.readOnlyHint is None]
    assert not unset, f"읽기/쓰기를 안 밝힌 도구: {unset}"


def test_tools_that_leave_something_on_disk_are_not_read_only(tools):
    """읽기 표지는 "남기는 것이 없다" 는 약속이다 — 이름이 아니라 효과로 가른다.

    `meeting_get_briefing` 이 읽기가 아닌 까닭 — 원장의 전달 기록을 바꾸고 디스크에 남긴다.
    두 번 부르면 첫 전달과 회상이 갈리므로 idempotent 도 아니다.
    """
    by_name = {t.name: t for t in tools}
    writers = {
        "report_ingest", "report_fragmentize", "meeting_start", "meeting_get_briefing",
        "meeting_submit_turn", "meeting_close", "scenario_build", "scenario_patch",
        "render_submit", "qa_run", "scene_html", "scene_still", "approval_record",
    }
    for name in writers:
        assert by_name[name].annotations.readOnlyHint is False, f"{name} 이 읽기로 표시됐다"
    assert by_name["meeting_get_briefing"].annotations.idempotentHint is False
    assert by_name["render_submit"].annotations.openWorldHint is True   # TTS 를 부른다
    assert by_name["scenario_patch"].annotations.destructiveHint is True


def test_closed_vocabularies_are_enums(tools):
    """C3 — 정해진 낱말 집합은 enum 으로 낸다. 코드에 이미 상수가 있던 것들이다."""
    by_name = {t.name: t for t in tools}

    def enum_of(tool: str, arg: str) -> set[str]:
        v = (by_name[tool].inputSchema or {}).get("properties", {})[arg]
        for b in _branches(v):
            if b.get("enum"):
                return set(b["enum"])
            if b.get("type") == "array":
                for ib in _branches(b.get("items") or {}):
                    if ib.get("enum"):
                        return set(ib["enum"])
            ref = b.get("$ref") or ""
            if ref.startswith("#/$defs/"):
                d = (by_name[tool].inputSchema or {}).get("$defs", {}).get(ref.split("/")[-1], {})
                if d.get("enum"):
                    return set(d["enum"])
        return set()

    assert "design_review" in enum_of("meeting_start", "type")
    assert enum_of("render_submit", "targets") == {"video", "pptx", "html", "pdf", "docx"}
    assert enum_of("render_submit", "pptx_mode") == {"hybrid", "image"}
    assert enum_of("render_submit", "doc_style") == {"report", "brief", "memo"}
    assert enum_of("approval_record", "decision") == {"approve", "reject"}
    assert "golden" in enum_of("approval_record", "point")
    assert "overflow" in enum_of("qa_run", "gates")


def test_counting_arguments_have_bounds(tools):
    """C4 — 개수·비율에 상·하한. 상한이 없으면 모델이 200·1000 을 넣는다."""
    by_name = {t.name: t for t in tools}

    def bounds(tool: str, arg: str) -> dict:
        v = (by_name[tool].inputSchema or {}).get("properties", {})[arg]
        for b in _branches(v):
            got = {k: b[k] for k in ("minimum", "maximum", "exclusiveMinimum", "maxItems")
                   if k in b}
            if got:
                return got
        return {}

    assert bounds("meeting_list", "limit") == {"minimum": 1, "maximum": 200}
    assert bounds("render_submit", "fps") == {"minimum": 1, "maximum": 120}
    assert bounds("meeting_submit_turn", "round_no") == {"minimum": 0, "maximum": 20}
    assert bounds("scenario_patch", "ops").get("maxItems") == 50


def test_vocabulary_literals_match_their_source_constants():
    """Literal 을 손으로 적으면 상수가 바뀔 때 스키마가 조용히 거짓이 된다."""
    from wdmcp.schemas import _assert_ops_match
    from wdmcp.server import _assert_vocab_matches

    _assert_vocab_matches()
    _assert_ops_match()


def test_list_tools_declare_truncation(tools):
    """C8 — 잘랐으면 잘랐다고 밝힌다. 109건 중 20건을 주면서 count 20 만 적으면 거짓이다."""
    from wdweb.deliberation import call_tool

    few = call_tool("meeting_list", limit=1)["data"]
    assert {"count", "total", "truncated"} <= set(few)
    if few["total"] > 1:
        assert few["truncated"] is True
        assert few["count"] == 1

    mods = call_tool("module_list", limit=1)["data"]
    assert {"count", "total", "truncated"} <= set(mods)
    if mods["total"] > 1:
        assert mods["truncated"] is True

    # 한도를 넘겨 받으면 truncated 는 거짓이어야 한다 — 거꾸로도 거짓말이면 안 된다
    allm = call_tool("meeting_list", limit=200)["data"]
    assert allm["truncated"] is (allm["total"] > allm["count"])


def test_unbounded_list_tools_have_a_limit(tools):
    """목록을 돌려주는 도구에는 한도 인자가 있어야 한다 — 없으면 응답이 무한정 커진다."""
    by_name = {t.name: t for t in tools}
    for name in ("meeting_list", "module_list"):
        props = (by_name[name].inputSchema or {}).get("properties") or {}
        assert "limit" in props, f"{name} 에 limit 이 없다"
