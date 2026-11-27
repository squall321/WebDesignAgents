# wdmcp 서버 — 경로 A FastMCP stdio 어댑터. 심의·파이프라인·렌더 툴 11종을 봉투로 노출 (LLM 무호출)
from __future__ import annotations

import importlib
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, get_args

import structlog
import yaml
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field, ValidationError

from wdcore.config import get_settings
from wdcore.errors import WebDesignAgentsError
from wdcore.meetings import MEETING_TEMPLATES, MeetingEngine
from wdcore.models import (
    Artifact,
    ArtifactType,
    Citation,
    MeetingMeta,
    MeetingTurn,
    MeetingType,
    RoundSpec,
    SpeakerRole,
    Stance,
)
from wdcore.registry.registry import Registry, load_registry

from . import jobs
from .envelope import (
    INSTR_FRAGMENTIZED,
    INSTR_INGESTED,
    INSTR_STATUS,
    briefing_instructions,
    error_envelope,
    meeting_closed_instructions,
    meeting_started_instructions,
    ok_envelope,
    qa_instructions,
    render_status_instructions,
    render_submitted_instructions,
    scenario_built_instructions,
    turn_accepted_instructions,
)
from .schemas import (
    DOC_STYLES,
    PPTX_MODES,
    PatchOp,
    DOC_TARGETS,
    RENDER_TARGETS,
    BriefingCard,
    BriefingFact,
    BriefingOut,
    BriefingRound,
    BriefingSpeaker,
    FragmentizeOut,
    FragmentPreview,
    MeetingCloseOut,
    MeetingStartOut,
    MeetingStatusOut,
    ModuleIndexEntry,
    ModulesDelivery,
    NextSpeakerInfo,
    PersonaDelivery,
    QaGateResult,
    QaRunOut,
    RenderSubmitOut,
    ReportIngestOut,
    RoundInfo,
    ScenarioBuildOut,
    ScenarioPatchOut,
    SceneBrief,
    SceneHtmlOut,
    SceneInfo,
    SceneListOut,
    SceneStillOut,
    SpeakingRules,
    SubmitTurnOut,
    TurnGist,
)
from .session import MeetingLedger, get_session, split_fact_structure

log = structlog.get_logger("wdmcp.server")

REPO_ROOT = Path(__file__).resolve().parents[2]

# ── 인자 계약 (MCP 공통 계약 C2·C3·C4) ────────────────────────────────────
#
# 게이트웨이에는 cae00 기준 도구가 2,000개 가까이 모인다. 모델은 이름·설명·인자 스키마
# 셋으로만 고르므로, 인자 설명이 비면 값을 지어내고 닫힌 어휘를 틀리게 적는다.
# 닫힌 어휘는 **이미 코드에 상수로 있던 것**을 스키마로 옮긴 것이다 — 두 군데가 같은 말을
# 하지 않도록 상수와 대조해 기동에서 검사한다(_assert_vocab_matches).
#
# 이름에 Arg 를 붙이는 까닭 — 이 모듈은 이미 같은 뜻의 **enum·모델**을 import 하고 있다
# (wdcore.models.MeetingType 등). 접미 없이 쓰면 그것을 가려서 `MeetingType(type)` 가
# `Cannot instantiate typing.Literal` 로 죽는다 — stdio 스모크가 그렇게 잡아 줬다.

MeetingTypeArg = Literal["brainstorm", "design_review", "tradeoff",
                      "scenario_build", "module_review", "format_review"]
RenderTargetArg = Literal["video", "pptx", "html", "pdf", "docx"]
DocStyleArg = Literal["report", "brief", "memo"]
PptxModeArg = Literal["hybrid", "image"]
SceneHtmlModeArg = Literal["light", "self"]
ApprovalPointArg = Literal["participants", "scenario", "shipping", "action_items", "golden"]
ApprovalDecisionArg = Literal["approve", "reject"]
ModuleKindArg = Literal["scene-template", "metaphor", "theme"]
# 게이트는 번호·이름 둘 다 받는다(wdqa.gates._normalize_gates). 스키마도 둘 다 적는다.
GateNameArg = Literal["mapping", "length", "contrast", "font", "overflow",
                   "determinism", "frame_match", "1", "2", "3", "4", "5", "6", "7"]

_MeetingId = Annotated[str, Field(
    description="meeting_start 가 돌려준 회의 id. 회의 본문·원장은 이 id 로만 닿는다.")]
_RunId = Annotated[str, Field(
    description="report_ingest 가 돌려준 실행 id. data/pipeline/{run_id}/ 아래에 "
                "보고서·조각·시나리오가 쌓인다.")]


def _assert_vocab_matches() -> None:
    """Literal 과 그 원천 상수가 어긋나면 기동에서 터뜨린다.

    주석으로 "상수에서 옮겼다" 고 적어 두면 다음 사람이 상수만 고치고 Literal 을 둔다 —
    그러면 스키마가 조용히 거짓이 된다. 이 저장소가 여러 번 겪은 꼴이라 검사로 못박는다.
    """
    pairs = [
        ("MeetingTypeArg", set(get_args(MeetingTypeArg)),
         {getattr(k, "value", k) for k in MEETING_TEMPLATES}),
        ("RenderTargetArg", set(get_args(RenderTargetArg)), set(RENDER_TARGETS)),
        ("DocStyleArg", set(get_args(DocStyleArg)), set(DOC_STYLES)),
        ("PptxModeArg", set(get_args(PptxModeArg)), set(PPTX_MODES)),
    ]
    for name, literal, source in pairs:
        if literal != source:
            raise RuntimeError(
                f"{name} 이 원천 상수와 어긋난다 — Literal {sorted(literal)} / 상수 {sorted(source)}"
            )


_assert_vocab_matches()


# HTTP(streamable) 모드는 wdweb 이 loopback 바인드 + Caddy 프록시 뒤에서 서빙하므로
# Host 검증(DNS rebinding 보호)은 끈다 — ThermalShockMCP·LaminateAnalyzerMCP 와 동일 전제.
# stdio 모드(경로 A)에는 이 설정이 영향을 주지 않는다.
#
# stateless_http=True — 요청마다 전송·세션을 새로 만들고 서버는 연결을 들고 있지 않는다
# (2026-11-27 사용자 결정 "이 프로젝트는 모두 stateless 로").
#
# 바꾸기 전에 서버→클라이언트 채널을 전수 확인했다. stateless 에서 버려지는 넷
# (elicitation · sampling · list_changed 알림 · roots)을 **한 곳도 쓰지 않는다.**
#
# 세션 친화성은 이미 끊어 둔 상태다. 유일하게 호출 사이를 잇던 것이 회의 원장인데,
# `@_with_ledger` 가 호출마다 meeting_id 로 디스크에서 되살리고 저장한다(원장을 읽는 6곳이
# 전부 그 데코레이터 안이다). 그래서 요청마다 SessionState 가 새로 생겨도 잃는 것이 없다.
# 봉투의 session_id·started_at 은 요청마다 달라지지만 아무도 그 값을 열쇠로 쓰지 않는다.
mcp = FastMCP(
    name="webdesignagents",
    stateless_http=True,
    instructions=(
        "전문가 심의 기반 발표자료(영상/PPT) 자동 생성 플랫폼. 이 서버는 발언을 생성하지 않는다. "
        "일반 흐름: report_ingest → report_fragmentize → meeting_start(참가자 명시)로 심의를 열고 → "
        "클라이언트(당신)가 브리핑의 페르소나를 연기해 턴을 제출하며 → 폐회 후 scenario_build → "
        "render_submit/render_status → qa_run으로 산출물을 검증한다. "
        "각 응답의 claude_instructions를 반드시 따르라."
    ),
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

# ── 코어 서비스 (지연 조립 + 테스트 리셋) ────────────────────────────

_registry: Registry | None = None


def get_registry() -> Registry:
    """페르소나 레지스트리를 지연 로드해 캐시한다. 회의 상태의 진실은 파일이므로 캐시와 무관하다."""
    global _registry
    if _registry is None:
        _registry = load_registry()
    return _registry


def reset_services() -> None:
    """캐시된 레지스트리를 비운다 (테스트에서 WDA_* 환경 변경 후 호출)."""
    global _registry
    _registry = None


def _engine() -> MeetingEngine:
    """호출 시점 설정으로 조립하는 회의 엔진. 회의 상태의 진실은 항상 파일에 있다.

    저장소는 주인 있는 회의를 그 주인(확인된 신원)에게만 보이는 것이다(포털 계약 M3) — 모든 회의 도구가 이 문을 지난다.
    """
    from .ownership import OwnedMeetingStore

    return MeetingEngine(OwnedMeetingStore(get_settings().meetings_dir), get_registry())


def modules_root() -> Path:
    return Path(os.environ.get("WDA_MODULES_ROOT", str(REPO_ROOT / "modules")))


def _schema_constraints(module_path: str) -> tuple[str, str]:
    """템플릿 schema.json 에서 (배열 개수 제약, x-read 필드) 를 읽는다.

    포맷에 베껴 적지 않고 **스키마를 가리킨다** — 베끼면 템플릿이 올라갈 때 어긋난다.
    게이트2 가 재는 대상은 x-read 가 붙은 필드이므로, 그것이 무엇인지 알아야 낭독 예산을
    화면 카피로 잘못 계산하지 않는다(format_review 2026-10-24 조건 A1).
    """
    path = modules_root().parent / module_path / "schema.json"
    if not path.is_file():
        return "", ""
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    counts, reads = [], []

    def walk(node: Any, name: str = "") -> None:
        if not isinstance(node, dict):
            return
        if node.get("x-read") and name:
            reads.append(name)
        if node.get("type") == "array" and name:
            lo, hi = node.get("minItems"), node.get("maxItems")
            if lo is not None or hi is not None:
                counts.append(f"{name} {lo if lo is not None else '?'}~{hi if hi is not None else '?'}")
            walk(node.get("items"), name)
            return
        for key, child in (node.get("properties") or {}).items():
            walk(child, f"{name}.{key}" if name else key)

    walk(schema)
    return ", ".join(counts), ", ".join(reads)


def _load_module_index() -> list[ModuleIndexEntry]:
    """modules/registry.yaml에서 모듈 축약 인덱스를 만든다 (id·용도 한 줄·props·in_scope)."""
    path = modules_root() / "registry.yaml"
    if not path.is_file():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: list[ModuleIndexEntry] = []
    for m in raw.get("modules", []):
        try:
            out.append(
                ModuleIndexEntry(
                    id=str(m.get("id", "")),
                    type=str(m.get("type", "scene-template")),
                    status=str(m.get("status", "draft")),
                    version=str(m.get("version", "")),
                    nat_default=m.get("nat_default"),
                    summary=str(m.get("summary", "")),
                    **dict(zip(("structure", "read_fields"),
                               _schema_constraints(str(m.get("path", ""))))),
                    props=str(m.get("props", "")),
                    in_scope_hint=str(m.get("in_scope_hint", "")),
                )
            )
        except ValidationError:  # 인덱스 1행 오류가 브리핑 전체를 막지 않는다
            continue
    return out


# ── 파이프라인 run 파일 (파일이 진실) ─────────────────────────────────


def _run_dir(run_id: str) -> Path:
    return get_settings().pipeline_dir / run_id


def _new_run_id() -> str:
    return f"run-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"


def _load_fragments(run_id: str) -> list[dict]:
    """data/pipeline/{run_id}/fragments.json을 로드한다. 없으면 FileNotFoundError."""
    path = _run_dir(run_id) / "fragments.json"
    if not path.is_file():
        raise FileNotFoundError(f"fragments.json 없음: {path}")
    frags = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(frags, list):
        raise ValueError(f"fragments.json 형식 오류(리스트 아님): {path}")
    return frags


def _lazy_import(module: str):
    """병렬 개발 중인 모듈의 지연 import. (module | None, 오류 문자열 | None)을 반환한다."""
    try:
        return importlib.import_module(module), None
    except Exception as exc:  # ImportError 포함 — 미완성/문법 오류 모두 봉투로 강등
        return None, f"{type(exc).__name__}: {exc}"


# ── 회의 헬퍼 ────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"[0-9A-Za-z가-힣]{2,}")


def _score_fragment(frag_text: str, query_tokens: set[str]) -> int:
    return len(set(_TOKEN_RE.findall(frag_text)) & query_tokens)


def _recent_turns(turns: list[MeetingTurn], n: int = 3) -> list[TurnGist]:
    """최근 n턴의 요지 (브리핑·현황 표시용)."""
    out: list[TurnGist] = []
    for t in turns[-n:]:
        first_line = (t.content_md.strip().splitlines() or [""])[0]
        out.append(
            TurnGist(
                turn_no=t.turn_no,
                speaker=t.expert_id or t.role.value,
                stance=t.stance,
                gist=first_line[:150],
            )
        )
    return out


def _next_speaker_info(
    engine: MeetingEngine, meta: MeetingMeta, turns: list[MeetingTurn]
) -> NextSpeakerInfo | None:
    """다음 발언자 요약. 폐회됐거나 전 라운드 종료면 None."""
    try:
        role, expert_id, spec, _ = engine.next_speaker(meta, turns)
    except ValueError:
        return None
    return NextSpeakerInfo(
        role=role.value, expert_id=expert_id, round_no=meta.round_index, round_name=spec.name,
    )


def _speaking_rules(spec: RoundSpec, round_no: int) -> SpeakingRules:
    return SpeakingRules(
        round_no=round_no,
        round_name=spec.name,
        citation_required=spec.citation_required,
        stance_enum=list(get_args(Stance)),
        artifact_types=[a.value for a in ArtifactType],
        length_hint="200~1500자, 1인칭, 자기 도메인 관점 유지",
        citation_note="citations의 ref에는 이 회의 브리핑으로 전달된 카드 ID 또는 조각(frag) ID만 쓸 수 있다.",
    )


_TIER_ORDER = {"core": 0, "checklist": 1, "failure_mode": 2, "deep": 3}


def _cards_for_briefing(persona_id: str, ledger: MeetingLedger, top_k: int = 3):
    """발언 페르소나의 지식카드 top_k — 신규는 본문 full, 기전달은 ID recall."""
    cards = get_registry().cards_for(persona_id)
    cards = sorted(cards, key=lambda c: (_TIER_ORDER.get(c.tier.value, 9), c.id))[:top_k]
    new_cards = [c for c in cards if c.id not in ledger.delivered_cards]
    already = sorted(c.id for c in cards if c.id in ledger.delivered_cards)
    return new_cards, already


def _facts_for_briefing(
    ledger: MeetingLedger, query: str, top_k: int = 5
) -> list[BriefingFact]:
    """run 조각 중 미전달분을 단순 키워드 겹침으로 top_k 선별해 [F#] 마커로 전달한다."""
    if not ledger.run_id:
        return []
    # 이 고침(M3) 전에 열린 회의는 주인 없이 주인 있는 run 을 물고 있을 수 있다 — 그 조각은 확인된 주인에게만 나간다
    if _closed_to_caller(run_ids=[ledger.run_id]):
        return []
    try:
        frags = _load_fragments(ledger.run_id)
    except (FileNotFoundError, ValueError):
        return []
    qtokens = set(_TOKEN_RE.findall(query))
    fresh = [f for f in frags if str(f.get("frag_id", "")) not in ledger.delivered_fragments]
    ranked = sorted(
        fresh,
        key=lambda f: (-_score_fragment(str(f.get("text", "")), qtokens), str(f.get("frag_id"))),
    )[:top_k]
    markers = ledger.next_fact_markers(len(ranked))
    facts: list[BriefingFact] = []
    for m, f in zip(markers, ranked):
        frag_id = str(f.get("frag_id", ""))
        src = f.get("source") or {}
        source = (
            f"p.{src.get('page')} {src.get('block_id', '')}".strip()
            if isinstance(src, dict)
            else str(src)
        )
        # 구조 조각은 요약 한 줄을 structured 로 분리한다 (text 는 요약을 뗀 본문)
        summary, body = split_fact_structure(f)
        facts.append(
            BriefingFact(
                marker=m,
                ref=frag_id,
                type=str(f.get("type", "")),
                text=body,
                source=source,
                confidence=f.get("confidence"),
                widget=str(f.get("widget") or f.get("widget_type") or ""),
                structured=summary,
            )
        )
    return facts


def _format_facts_for_briefing(ledger: MeetingLedger, top_k: int = 6) -> list[BriefingFact]:
    """포맷이 쌓아 온 노하우를 인용 가능한 근거로 만든다 (프리셋·교훈·골든·실적).

    포맷 심의의 증거는 보고서 조각이 아니라 그 장르 자신이다. 이걸 싣지 않으면
    지식카드가 없는 페르소나는 인용 필수 라운드에서 발언 자체가 불가능하다 —
    format_review 가 열리지 않던 실제 이유다(2026-08-28).
    """
    if not ledger.format_id:
        return []
    try:
        from wdpipeline.format import load_format
    except ImportError:
        return []
    try:
        spec = load_format(ledger.format_id)
    except (FileNotFoundError, ValueError):
        return []

    fid = ledger.format_id
    rows: list[tuple[str, str, str]] = []   # (ref, type, text)
    rows.append((
        f"FMT:{fid}#spec", "format_spec",
        f"무대 {spec.stage.w}×{spec.stage.h} · 길이 target {spec.duration.target}s "
        f"(min {spec.duration.min} / max {spec.duration.max}) · 골격 {len(spec.skeleton)}씬 "
        f"({' → '.join(spec.skeleton)}) · 산출 {', '.join(spec.outputs)} · 테마 {spec.theme}",
    ))
    rows.append((
        f"FMT:{fid}#status", "format_status",
        f"status={spec.status} · usage_count={spec.usage_count} · "
        f"골든 run_id={spec.golden.run_id or '(미등록)'} 산출물 {len(spec.golden.artifacts)}건 · "
        f"qa_report={spec.golden.qa_report or '(없음)'}",
    ))
    if spec.presets.dur_plan:
        total = sum(spec.presets.dur_plan.values())
        rows.append((
            f"FMT:{fid}#dur_plan", "format_preset",
            f"확정 구간 예산 Σ{total:.1f}초 — "
            + ", ".join(f"{k} {v}" for k, v in spec.presets.dur_plan.items()),
        ))
    if spec.presets.copy_guide:
        rows.append((
            f"FMT:{fid}#copy_guide", "format_preset",
            f"자수 상한 {len(spec.presets.copy_guide)}개 필드 — "
            + ", ".join(f"{k}≤{v}" for k, v in list(spec.presets.copy_guide.items())[:8])
            + (" …" if len(spec.presets.copy_guide) > 8 else ""),
        ))
    for i, lesson in enumerate(spec.lessons, start=1):
        rows.append((f"FMT:{fid}#lesson-{i}", "format_lesson", lesson))

    fresh = [r for r in rows if r[0] not in ledger.delivered_fragments][:top_k]
    markers = ledger.next_fact_markers(len(fresh))
    return [
        BriefingFact(marker=m, ref=ref, type=typ, text=text, source=f"formats/{fid}/format.yaml")
        for m, (ref, typ, text) in zip(markers, fresh)
    ]


# ── 회의 툴 5종 ───────────────────────────────────────────────────────


def _roster_line() -> str:
    """로스터 한 줄. 힌트를 만드는 모든 자리가 이걸 쓴다.

    ⚠ 예전에는 participants 가 빈 배열일 때만 로스터를 알려 줬다. 유효하지 않은 id 를
    넣으면 PERSONA_NOT_FOUND 의 hint 가 빈 문자열이라, 클라이언트는 무엇이 유효한지
    알 방법이 없었다 — 두 분기 위에 로스터가 있는데도. 실제로 외부 Claude 가 그럴듯한
    id 를 여덟 개 시도하다 "페르소나 등록이 안 돼 있다"고 결론내고 포기했다.
    """
    return ", ".join(f"{x.id}({x.abbr})" for x in get_registry().summaries())


# ── W-4 주인 있는 run 차단 ──────────────────────────────────────────────
#
# MCP 의 신원은 확인할 수 없으므로(게이트웨이가 상주 세션 하나로 서비스 토큰을 싣는다)
# 주인 있는 run 은 **없는 것으로** 답한다. 핸들러마다 넣지 않고 한 겹으로 싼다 — 도구가
# 늘어날 때 잊히지 않게.
# W-18 — 게이트웨이 사람별 위임으로 **확인된** 호출자(서명된 단언, wdmcp.delegation)가 그 run 의
# 주인이면 연다. 위임이 꺼진 박스(기본) · 단언 없는 호출은 종전 그대로 닫힌다.

_RUN_ARGS = ("run_id",)
_PATH_ARGS = ("scenario_path", "build_dir", "run_dir", "build_path")


def _closed_to_caller(*, run_ids=(), paths=()) -> bool:
    """이 호출이 가리키는 주인 있는 run 이 호출자에게 닫혀 있는가 — 확인된 주인에게만 연다(W-4 · W-18)."""
    from .delegation import caller
    from .ownership import closed_to

    # 먼저 '확인된 신원 없음' 으로 본다 — 대부분의 호출은 주인 있는 run 을 가리키지 않아 단언을 읽을 일이 없다
    if not closed_to(None, run_ids=run_ids, paths=paths):
        return False
    who = caller()
    return who is None or closed_to(who, run_ids=run_ids, paths=paths)


def _block_owned(fn):
    """run_id·서버 경로가 주인 있는 run 을 가리키면 NOT_FOUND 로 답한다(W-4)."""
    import functools
    import inspect

    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        bound = sig.bind_partial(*args, **kwargs)
        if _closed_to_caller(run_ids=[bound.arguments.get(k) for k in _RUN_ARGS],
                             paths=[bound.arguments.get(k) for k in _PATH_ARGS]):
            return error_envelope(
                get_session(), "NOT_FOUND",
                "해당 run 을 찾을 수 없다.",
                "웹에서 신원과 함께 만든 실행은 그 주인만 다룬다 — 웹 콘솔에서 이어가라.",
            )
        return fn(*args, **kwargs)

    return wrapper


# ── 회의 원장 영속화 (C-7) ──────────────────────────────────────────────
#
# 원장(known_refs)은 프로세스 메모리에만 살았다. MCP 서버가 재기동하면 회의 본문은
# 디스크에 남는데 인용 화이트리스트만 사라져 **정당한 인용이 환각으로 거부된다** —
# 그 회의는 인용 필수 라운드를 더 진행할 수 없다(실측 2026-11-01). 웹 경로는 이미
# 회의 디렉터리에 저장하고 있었으므로 같은 파일을 쓴다.


def _with_ledger(fn):
    """호출 전 디스크 원장을 세션에 되살리고, 호출 뒤 저장한다.

    meeting_id 는 인자에서 찾고, meeting_start 처럼 없으면 **응답에서** 찾는다.
    use_session 으로 외부(웹)가 세션을 쥐고 있으면 그쪽이 저장을 책임지므로 건드리지 않는다.
    """
    import functools
    import inspect

    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from .ledger_store import hydrate, persist
        from .session import _override

        bound = sig.bind_partial(*args, **kwargs)
        mid = bound.arguments.get("meeting_id")
        state = get_session()
        outer_owns = _override.get() is not None   # 웹 경로가 이미 쥐고 있다
        if mid and not outer_owns:
            hydrate(state, str(mid))
        out = fn(*args, **kwargs)
        if not outer_owns:
            mid = mid or ((out.get("data") or {}).get("meeting_id") if out.get("ok") else None)
            if mid:
                persist(state, str(mid))
        return out

    return wrapper


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def meeting_personas() -> dict:
    """회의에 넣을 수 있는 전문가 로스터 — meeting_start 의 participants 에 쓸 id 목록이다.

    **회의를 열기 전에 먼저 부른다.** 여기 없는 id 를 넣으면 meeting_start 가 거절한다.
    누가 무엇을 보는 사람인지(역할 · 관심사)까지 함께 오므로 심의 성격에 맞게 고를 수 있다.

    돌려주는 것 — 페르소나마다 id · 이름 · 역할 · 한 줄 소개. 읽기 전용이고 인자가 없다.
    고른 순서가 그대로 발언 순서가 되므로, 쟁점을 먼저 세울 사람을 앞에 두는 것이 좋다.
    """
    state = get_session()
    rows = [
        {
            "id": x.id,
            "abbr": x.abbr,
            "category": x.category,
            "name_ko": x.name_ko,
            "name_en": x.name_en,
            "status": x.status.value if hasattr(x.status, "value") else str(x.status),
            "boundary_statement": x.boundary_statement,
        }
        for x in get_registry().summaries()
    ]
    return ok_envelope(
        state,
        {"count": len(rows), "personas": rows,
         "meeting_types": [t.value for t in MeetingType]},
        "이 중 5~8인을 골라 meeting_start(participants=[id,...]) 로 회의를 연다. "
        "확정한 순서가 곧 발언 순서다.",
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=False,
))
@_with_ledger
def meeting_start(
    topic: Annotated[str, Field(description="회의 주제 한 문장. 브리핑 머리에 그대로 실린다.",
                                min_length=1, max_length=200)],
    type: Annotated[MeetingTypeArg, Field(description="회의 틀. 틀이 라운드 구성·인용 필수 여부를 정한다.")],
    participants: Annotated[list[str], Field(
        description="페르소나 id 배열(둘 이상). 확정 순서가 곧 발언 순서다. 고를 수 있는 "
                    "id 는 meeting_personas 가 돌려준다. 비우면 로스터를 담은 오류 봉투가 "
                    "돌아온다 — 스키마로 막지 않는 까닭은 그 안내가 더 쓸모 있어서다.",
        max_length=8)],
    run_id: Annotated[str | None, Field(
        description="report_ingest 의 실행 id. 주면 그 조각들이 [F#] 근거이자 인용 "
                    "화이트리스트가 된다. 없으면 보고서 근거 없이 연다.")] = None,
    format_id: Annotated[str | None, Field(
        description="포맷 id(예 delib-16x9). 주면 그 포맷의 명세·프리셋·교훈·골든이 "
                    "[F#] 근거로 실린다. 고를 수 있는 값은 format_list 가 돌려준다.")] = None,
) -> dict:
    """회의를 생성한다. participants(페르소나 id 배열)는 명시 필수 — 확정 순서가 곧 발언 순서다.

    run_id를 주면 data/pipeline/{run_id}/fragments.json의 frag_id들이 브리핑 [F#] 근거이자
    인용 화이트리스트(known_refs)의 원천이 된다.

    format_id를 주면 그 포맷의 명세·프리셋·교훈·골든이 [F#] 근거로 실린다
    (ref 는 `FMT:{format_id}#lesson-1` 꼴). format_review 처럼 보고서가 아니라 장르
    자체를 심사하는 회의는 이것이 유일한 증거다 — 없으면 지식카드가 없는 페르소나는
    인용 필수 라운드에서 발언할 수 없다.
    """
    state = get_session()
    try:
        mtype = MeetingType(type)
    except ValueError:
        return error_envelope(
            state,
            "INVALID_TYPE",
            f"지원하지 않는 회의 유형: {type!r}",
            f"type은 {'/'.join(t.value for t in MeetingType)} 중 하나다.",
        )
    if not participants:
        return error_envelope(
            state,
            "PARTICIPANTS_REQUIRED",
            "participants가 비어 있다. 참가 페르소나를 명시해야 회의를 생성할 수 있다.",
            f"meeting_personas 로 목록을 받을 수 있다. 로스터: {_roster_line()}",
        )
    if format_id:
        from wdpipeline.format import list_formats

        known = list_formats()
        if format_id not in known:
            return error_envelope(
                state, "FORMAT_NOT_FOUND", f"알 수 없는 포맷: {format_id}",
                f"쓸 수 있는 포맷: {', '.join(known)}",
            )
    fragments_loaded = 0
    owner = None
    if run_id:
        try:
            if _closed_to_caller(run_ids=[run_id]):
                # 남 · 확인된 신원 없음 — 없는 run 과 같은 답이다(있는지도 알리지 않는다, 포털 계약 M3 · W-4)
                raise FileNotFoundError(f"fragments.json 없음: {_run_dir(run_id) / 'fragments.json'}")
            fragments_loaded = len(_load_fragments(run_id))
        except (FileNotFoundError, ValueError) as exc:
            return error_envelope(
                state, "RUN_NOT_FOUND", str(exc),
                "report_ingest → report_fragmentize로 run을 먼저 만들거나 run_id를 빼고 호출하라.",
            )
        # 주인 있는 run 을 문 회의는 그 run 의 주인 것이다 — 브리핑이 그 보고서의 조각을 싣는다
        from .ownership import run_owner

        owner = run_owner(run_id)
    engine = _engine()
    try:
        meta = engine.create(mtype, topic, participants, owner=owner)
    except WebDesignAgentsError as exc:
        # 힌트 없이 코드만 돌려주면 클라이언트는 무엇을 고쳐야 하는지 모른다.
        return error_envelope(
            state, exc.error_code.upper(), exc.message,
            f"유효한 id 는 이것뿐이다(meeting_personas 로도 받을 수 있다). "
            f"로스터: {_roster_line()}",
        )
    except ValueError as exc:
        return error_envelope(
            state, "INVALID_PARTICIPANTS", str(exc),
            f"meeting_personas 로 목록을 확인하라. 로스터: {_roster_line()}",
        )
    ledger = state.ledger(meta.id)
    ledger.run_id = run_id
    ledger.format_id = format_id
    data = MeetingStartOut(
        meeting_id=meta.id,
        type=meta.type.value,
        topic=meta.topic,
        participants=list(meta.participants),
        run_id=run_id,
        fragments_loaded=fragments_loaded,
        rounds=[
            RoundInfo(
                round_no=i,
                name=s.name,
                speaker_order=s.speaker_order,
                cycles=s.cycles,
                citation_required=s.citation_required,
            )
            for i, s in enumerate(MEETING_TEMPLATES[meta.type])
        ],
        next_speaker=_next_speaker_info(engine, meta, []),
    )
    return ok_envelope(
        state, data.model_dump(mode="json"), meeting_started_instructions(meta.type.value)
        , meta.id
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=False,
))
@_with_ledger
def meeting_get_briefing(meeting_id: _MeetingId) -> dict:
    """다음 발언자를 정하고 그 사람이 말하는 데 필요한 것을 한 묶음으로 준다.

    턴을 내기 **직전마다** 부른다. 차례만 확인하려면 meeting_status 를 쓴다 — 그쪽은
    읽기 전용이다.

    ⚠ **이 도구는 읽기가 아니다.** 부를 때마다 전달 원장이 바뀐다 — 그 전문가에게 처음이면
    페르소나 전문을, 두 번째부터는 짧은 회상만 준다. 그리고 **여기서 전달한 카드·조각 id 가
    그대로 인용 화이트리스트(known_refs)가 된다.** 받지 않은 ref 를 인용하면 다음 턴이
    환각으로 거부된다. 그러니 턴 없이 되풀이해 부르지 마라.

    돌려주는 것 — 라운드 지시 · 발언자 · 페르소나(전문 또는 회상) · 지식카드 ·
    근거 조각 [F#] · 모듈 축약 인덱스(회의당 1회) · 최근 턴 요지.
    """
    state = get_session()
    engine = _engine()
    try:
        meta, turns = engine.store.load(meeting_id)
    except FileNotFoundError as exc:
        return error_envelope(
            state, "NOT_FOUND", str(exc), "meeting_start가 반환한 meeting_id를 사용하라."
        )
    try:
        role, expert_id, spec, instruction = engine.next_speaker(meta, turns)
    except ValueError as exc:
        return error_envelope(
            state, "NO_NEXT_SPEAKER", str(exc), "meeting_close를 호출해 회의록을 생성하라."
        )

    ledger = state.ledger(meeting_id)
    recent = _recent_turns(turns)

    # 모듈 축약 인덱스 — 회의당 최초 1회만 full, 이후 ID recall (PLAN §6.3 토큰 최소화)
    index = _load_module_index()
    if not ledger.modules_delivered:
        ledger.modules_delivered = True
        modules = ModulesDelivery(
            delivery="full", index=index, module_ids=[m.id for m in index]
        )
    else:
        modules = ModulesDelivery(
            delivery="recall",
            module_ids=[m.id for m in index],
            recall="모듈 축약 인덱스는 이 회의에서 이미 전달되었다. ID로 참조하라.",
        )

    common = dict(
        meeting_id=meeting_id,
        topic=meta.topic,
        meeting_type=meta.type.value,
        round=BriefingRound(
            round_no=meta.round_index,
            name=spec.name,
            instruction=instruction,
            citation_required=spec.citation_required,
        ),
        modules=modules,
        recent_turns=recent,
        speaking_rules=_speaking_rules(spec, meta.round_index),
    )

    if role is SpeakerRole.moderator:
        data = BriefingOut(
            **common,
            speaker=BriefingSpeaker(role=role.value),
            persona=PersonaDelivery(
                delivery="none",
                note="모더레이터는 고정 역할이다. 참가자 발언의 요약·군집화·중재만 하고 새 기술 주장을 만들지 않는다.",
            ),
        )
        return ok_envelope(
            state,
            data.model_dump(mode="json"),
            briefing_instructions(
                "moderator", None, None, meta.round_index, False,
                meta.type.value, spec.citation_required,
            ),
        )

    persona = get_registry().get(expert_id)
    first_delivery = expert_id not in ledger.delivered_personas
    ledger.delivered_personas.add(expert_id)

    new_cards, already = _cards_for_briefing(expert_id, ledger)
    cards = [
        BriefingCard(
            card_id=c.id, title=c.title, confidence=c.confidence.value, body_md=c.body_md
        )
        for c in new_cards
    ]
    query = " ".join([meta.topic, instruction] + [r.gist for r in recent])
    # 포맷 근거를 먼저 싣는다 — 포맷 심의에서는 이게 유일한 증거다
    facts = _format_facts_for_briefing(ledger) + _facts_for_briefing(ledger, query)

    ledger.delivered_cards.update(c.card_id for c in cards)
    ledger.delivered_fragments.update(f.ref for f in facts)
    ledger.known_refs.update(c.card_id for c in cards)
    ledger.known_refs.update(f.ref for f in facts)

    if first_delivery:
        pd = PersonaDelivery(delivery="full", system_prompt=persona.persona.system_prompt)
    else:
        pd = PersonaDelivery(
            delivery="recall",
            recall=f"'{persona.name_ko}'({expert_id}) 페르소나는 이 회의에서 이미 전달되었다. 유지하라.",
        )
    data = BriefingOut(
        **common,
        speaker=BriefingSpeaker(role=role.value, expert_id=expert_id, name_ko=persona.name_ko),
        persona=pd,
        cards=cards,
        already_delivered_cards=already,
        facts=facts,
    )
    return ok_envelope(
        state,
        data.model_dump(mode="json"),
        briefing_instructions(
            "expert", persona.name_ko, expert_id, meta.round_index, first_delivery,
            meta.type.value, spec.citation_required,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=False,
))
@_with_ledger
def meeting_submit_turn(
    meeting_id: _MeetingId,
    round_no: Annotated[int, Field(
        description="이 발언이 속한 라운드 번호. 브리핑의 round.round_no 를 그대로 쓴다.",
        ge=0, le=20)],
    role: Annotated[SpeakerRole, Field(description="발언 역할. moderator 는 사회자 턴이다.")],
    content_md: Annotated[str, Field(
        description="발언 본문(마크다운). 인용 필수 라운드면 근거를 citations 에도 함께 싣는다.",
        min_length=1)],
    expert_id: Annotated[str | None, Field(
        description="발언하는 전문가 id. role=expert 면 필수이고 브리핑의 speaker 와 같아야 한다.")] = None,
    stance: Annotated[Stance | None, Field(
        description="이 발언의 태도. 판정 집계에 쓰인다.")] = None,
    citations: Annotated[list[Citation] | None, Field(
        description="근거 인용. ref 는 브리핑이 준 known_refs 안의 것이어야 하고 그 밖은 "
                    "환각으로 거부된다.", max_length=20)] = None,
    artifacts: Annotated[list[Artifact] | None, Field(
        description="이 턴이 낳은 산출물. verdict 라운드가 아닌데 decision 을 내면 라운드가 "
                    "일찍 닫히므로 주의한다.", max_length=20)] = None,
) -> dict:
    """발언 한 턴을 검증해 기록하고 다음 발언자를 예고한다.

    바로 앞에 meeting_get_briefing 을 부르고, 그 브리핑이 지목한 발언자로 낸다.

    무엇을 검증하는가 — ①차례(브리핑이 지목한 사람인가) ②라운드 번호 ③인용 필수 라운드면
    citations 가 있는가 ④**인용한 ref 가 그 회의에서 실제로 전달된 것인가**. ④에 걸리면
    환각으로 보고 거부한다. 거부는 예외가 아니라 ok=false 봉투로 오고 사유와 고칠 길이 함께 온다.

    **artifacts 주의** — verdict 라운드가 아닌데 decision 을 실으면 라운드가 일찍 닫혀
    남은 사람이 말하지 못한다. 심사 라운드의 산출물은 finding 이다.

    돌려주는 것 — 기록된 턴 번호 · 회의 상태 · 라운드 · 다음 발언자.
    """
    state = get_session()
    engine = _engine()
    try:
        meta, _ = engine.store.load(meeting_id)
    except FileNotFoundError as exc:
        return error_envelope(
            state, "NOT_FOUND", str(exc), "meeting_start가 반환한 meeting_id를 사용하라."
        )
    try:
        turn = MeetingTurn(
            round_no=round_no,
            role=SpeakerRole(role),
            expert_id=expert_id,
            stance=stance,
            content_md=content_md,
            citations=[Citation.model_validate(c) for c in citations or []],
            artifacts=[Artifact.model_validate(a) for a in artifacts or []],
        )
    except (ValidationError, ValueError) as exc:
        return error_envelope(
            state, "INVALID_TURN", str(exc), "브리핑 speaking_rules의 필드 규약에 맞춰 다시 제출하라."
        )
    ledger = state.ledger(meeting_id)
    try:
        accepted = engine.submit_turn(meta, turn, ledger.known_refs)
    except ValueError as exc:
        return error_envelope(
            state,
            "TURN_REJECTED",
            str(exc),
            "거부 사유를 반영해 수정 후 재제출하라. 인용은 브리핑으로 전달된 카드/조각 ref만 쓸 수 있다. "
            "차례가 불확실하면 meeting_get_briefing으로 현재 발언자를 다시 확인하라.",
        )
    _, turns = engine.store.load(meeting_id)
    next_info = _next_speaker_info(engine, meta, turns)
    data = SubmitTurnOut(
        turn_no=accepted.turn_no,
        status=meta.status.value,
        round_no=meta.round_index,
        next_speaker=next_info,
    )
    return ok_envelope(state, data.model_dump(mode="json"), turn_accepted_instructions(next_info), meeting_id)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_with_ledger
def meeting_status(meeting_id: _MeetingId) -> dict:
    """진행 중인 회의가 지금 어디까지 왔는지 요약한다 — 다음에 누가 말할 차례인지 포함.

    턴을 내기 전에 차례와 라운드를 확인할 때 쓴다. 다만 **발언에 필요한 것은 이 도구가
    아니라 meeting_get_briefing** 이다(페르소나·인용 가능한 근거를 함께 준다). 폐회한
    회의의 전문은 meeting_minutes 를 쓴다.

    돌려주는 것 — 회의 메타(주제·유형·상태) · 현재 라운드와 그 규약(인용 필수 여부) ·
    턴 수 · 최근 논점 몇 줄 · 다음 발언자 · 전달 원장 요약(이미 전달한 카드·근거 수).
    읽기 전용이라 몇 번 불러도 회의 상태가 바뀌지 않는다.
    """
    state = get_session()
    engine = _engine()
    try:
        meta, turns = engine.store.load(meeting_id)
    except FileNotFoundError as exc:
        return error_envelope(
            state, "NOT_FOUND", str(exc), "meeting_start가 반환한 meeting_id를 사용하라."
        )
    specs = MEETING_TEMPLATES[meta.type]
    ledger = state.ledger(meeting_id)
    data = MeetingStatusOut(
        meeting_id=meta.id,
        topic=meta.topic,
        type=meta.type.value,
        status=meta.status.value,
        participants=list(meta.participants),
        round_index=meta.round_index,
        total_rounds=len(specs),
        current_round=specs[meta.round_index].name if meta.round_index < len(specs) else None,
        turns_total=len(turns),
        recent_turns=_recent_turns(turns),
        next_speaker=_next_speaker_info(engine, meta, turns),
        delivered_personas=sorted(ledger.delivered_personas),
        known_refs_count=len(ledger.known_refs),
        modules_delivered=ledger.modules_delivered,
    )
    return ok_envelope(state, data.model_dump(mode="json"), INSTR_STATUS, meeting_id)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_with_ledger
def meeting_close(meeting_id: _MeetingId) -> dict:
    """회의를 닫고 회의록을 만든다 — 심의 결과를 산출물로 넘기기 전의 마지막 걸음이다.

    모든 라운드가 끝났을 때 부른다. 폐회 뒤에는 턴을 더 낼 수 없고, scenario_build 가
    이 회의의 결정·산출물을 읽어 시나리오를 조립할 수 있게 된다. 아직 진행 중인지
    확인하려면 meeting_status 를 쓴다.

    돌려주는 것 — 회의록 파일 경로와 요약 통계(총 턴 수 · 결정 수 · 액션아이템 수 ·
    미해결 쟁점 수). 이미 닫힌 회의를 다시 닫아도 같은 결과가 온다.
    """
    state = get_session()
    engine = _engine()
    try:
        meta, turns = engine.store.load(meeting_id)
    except FileNotFoundError as exc:
        return error_envelope(
            state, "NOT_FOUND", str(exc), "meeting_start가 반환한 meeting_id를 사용하라."
        )
    try:
        path = engine.close(meta, turns)
    except ValueError as exc:
        return error_envelope(state, "ALREADY_CLOSED", str(exc))
    decisions = sum(1 for t in turns for a in t.artifacts if a.type is ArtifactType.decision)
    data = MeetingCloseOut(
        meeting_id=meta.id,
        status=meta.status.value,
        closed_at=meta.closed_at.isoformat() if meta.closed_at else None,
        turns_total=len(turns),
        decisions=decisions,
        action_items=sum(
            1 for t in turns for a in t.artifacts if a.type is ArtifactType.action_item
        ),
        open_issues=sum(
            1 for t in turns for a in t.artifacts if a.type is ArtifactType.open_issue
        ),
        minutes_path=str(path),
    )
    return ok_envelope(
        state, data.model_dump(mode="json"),
        meeting_closed_instructions(meta.type.value, decisions),
    )


# ── 파이프라인 툴 4종 (wdpipeline 지연 import — 병렬 개발 계약) ────────


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=False,
))
def report_ingest(
    file: Annotated[str, Field(
        description="ReportArchive 보고서 JSON 파일 경로. 이 프로세스가 읽을 수 있는 자리여야 한다.",
        min_length=1)],
    assets_dir: Annotated[str | None, Field(
        description="보고서가 가리키는 그림·표 파일이 있는 디렉터리. 없으면 본문만 쓴다.")] = None,
    run_id: Annotated[str | None, Field(
        description="쓸 실행 id 를 직접 정한다. 비우면 서버가 만든다 — 같은 보고서를 다시 "
                    "넣으면서 같은 id 를 주면 그 자리를 덮는다.")] = None,
) -> dict:
    """ReportArchive 보고서 JSON 을 읽어 파이프라인이 쓰는 꼴로 정규화해 저장한다.

    모든 작업의 입구다 — 여기서 받은 run_id 로 report_fragmentize(조각 내기) →
    meeting_start(심의) → scenario_build(조립) → render_submit(산출) 로 이어진다.

    받는 꼴 — `_type: report_archive_draft_v1`. 본문은 페이지의 `content` 에 블록 id 별로
    있고, rich_text 는 {"markdown": ...}, heading 은 {"text": ...} 다. props 의
    default_text 는 본문이 아니다 — 텍스트를 가진 블록이 하나도 없으면 통째로 거절한다.

    돌려주는 것 — run_id · 정규화 파일 경로 · 제목 · 블록 수 · 뽑힌 텍스트 수.
    run_id 를 직접 주면 그 자리를 덮는다.
    """
    state = get_session()
    mod, err = _lazy_import("wdpipeline.ingest")
    if mod is None:
        return error_envelope(
            state, "PIPELINE_UNAVAILABLE",
            f"wdpipeline.ingest를 불러올 수 없다: {err}",
            "wdpipeline 모듈이 아직 구현 중일 수 있다. 구현 완료 후 다시 호출하라.",
        )
    src = Path(file)
    # 포털 계약 M3 — 주인 있는 실행의 원본 · 산출물은 확인된 주인에게만. 남 · 신원 없음에게는 없는 파일과 같은 답이다
    if not src.is_file() or _closed_to_caller(paths=[file]):
        return error_envelope(
            state, "FILE_NOT_FOUND", f"보고서 파일 없음: {src}",
            "ReportArchive에서 복사한 report_archive_draft_v1 JSON 파일 경로를 넘겨라.",
        )
    if _closed_to_caller(paths=[assets_dir], run_ids=[run_id]):
        # 남의 실행에 써 넣거나(run_id) 남의 실행 아래에서 그림을 읽지(assets_dir) 않는다 — _block_owned 와 같은 답
        return error_envelope(
            state, "NOT_FOUND", "해당 run 을 찾을 수 없다.",
            "웹에서 신원과 함께 만든 실행은 그 주인만 다룬다 — 웹 콘솔에서 이어가라.",
        )
    from .ownership import owned_runs_at, run_owner

    src_owned = owned_runs_at([file, assets_dir])
    if src_owned and run_id not in src_owned:
        # 주인이어도 그 원본을 주인 없는 새 실행으로 옮기지 않는다 — MCP 로 만든 실행은 주인이 없어(W-1) 누구에게나 열린 사본이 된다
        return error_envelope(
            state, "OWNED_COPY", "주인 있는 실행의 원본을 다른 실행으로 옮기지 않는다.",
            "그 실행을 다시 ingest 하려면 run_id 를 그 실행으로 주어라(또는 웹 콘솔에서 이어가라).",
        )
    rid = run_id or _new_run_id()
    # 주인 있는 실행에 다시 ingest 하면 그림을 서비스 자격(WDA_RA_*)으로 받지 않는다(웹 워커와 같은 규칙 — 포털 체크리스트 44행)
    ingest_kw = {"service_rest": False} if run_owner(rid) else {}
    try:
        norm = mod.ingest_report_file(src, Path(assets_dir) if assets_dir else None, **ingest_kw)
    except Exception as exc:
        return error_envelope(state, "INGEST_FAILED", f"{type(exc).__name__}: {exc}")
    run_dir = _run_dir(rid)
    run_dir.mkdir(parents=True, exist_ok=True)
    norm_path = run_dir / "report.norm.json"
    norm_path.write_text(json.dumps(norm, ensure_ascii=False, indent=2), encoding="utf-8")
    data = ReportIngestOut(
        run_id=rid,
        doc_id=norm.get("doc_id"),
        title=str(norm.get("title", "")),
        pages=len(norm.get("pages", [])),
        norm_path=str(norm_path),
    )
    return ok_envelope(state, data.model_dump(mode="json"), INSTR_INGESTED)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_block_owned
def report_fragmentize(run_id: _RunId) -> dict:
    """정규화한 보고서를 심의가 인용할 수 있는 **조각**으로 쪼갠다.

    report_ingest 바로 다음 걸음이다. 여기서 나온 frag_id 들이 meeting_start(run_id=…)의
    **인용 화이트리스트**가 된다 — 이 단계를 건너뛰면 인용 필수 라운드에서 전문가가
    아무 근거도 댈 수 없다.

    조각 종류 — Claim(주장) · Evidence(근거) · Case(사례) · Metric(수치) · CTA(요청).
    돌려주는 것 — run_id · fragments.json 경로 · 종류별 개수 · frag_id 목록.
    같은 run 을 다시 부르면 같은 조각이 나온다.
    """
    state = get_session()
    mod, err = _lazy_import("wdpipeline.fragmentize")
    if mod is None:
        return error_envelope(
            state, "PIPELINE_UNAVAILABLE",
            f"wdpipeline.fragmentize를 불러올 수 없다: {err}",
            "wdpipeline 모듈이 아직 구현 중일 수 있다. 구현 완료 후 다시 호출하라.",
        )
    norm_path = _run_dir(run_id) / "report.norm.json"
    if not norm_path.is_file():
        return error_envelope(
            state, "RUN_NOT_FOUND", f"report.norm.json 없음: {norm_path}",
            "report_ingest를 먼저 호출해 run을 만들어라.",
        )
    norm = json.loads(norm_path.read_text(encoding="utf-8"))
    try:
        frags = mod.fragmentize(norm)
    except Exception as exc:
        return error_envelope(state, "FRAGMENTIZE_FAILED", f"{type(exc).__name__}: {exc}")
    frags_path = _run_dir(run_id) / "fragments.json"
    frags_path.write_text(json.dumps(frags, ensure_ascii=False, indent=2), encoding="utf-8")
    by_type: dict[str, int] = {}
    for f in frags:
        by_type[str(f.get("type", "?"))] = by_type.get(str(f.get("type", "?")), 0) + 1
    data = FragmentizeOut(
        run_id=run_id,
        fragments_total=len(frags),
        by_type=by_type,
        preview=[
            FragmentPreview(
                frag_id=str(f.get("frag_id", "")),
                type=str(f.get("type", "")),
                text=str(f.get("text", ""))[:120],
            )
            for f in frags[:5]
        ],
        fragments_path=str(frags_path),
    )
    return ok_envelope(state, data.model_dump(mode="json"), INSTR_FRAGMENTIZED)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True,
    idempotentHint=False, openWorldHint=False,
))
@_block_owned
@_with_ledger
def scenario_build(
    meeting_id: _MeetingId,
    run_id: Annotated[str | None, Field(
        description="쓸 실행 id. 비우면 meeting_start 에 연결했던 run 을 쓴다.")] = None,
) -> dict:
    """폐회한 심의의 결정을 모아 시나리오(씬 목록)를 조립한다 — 심의와 산출물을 잇는 걸음이다.

    meeting_close 뒤에 부른다. 회의가 낸 decision · scenario_patch 산출물을 집계해 포맷의
    골격대로 씬을 배치하고, 각 씬 데이터를 템플릿 스키마(자수 상한 포함)에 맞게 다듬는다.
    LLM 을 부르지 않는 규칙 기반이다. 만든 뒤 고치려면 scenario_patch 를 쓴다.

    돌려주는 것 — 시나리오 파일 경로 · 씬 수 · 총 길이 · 씬별 요약. **기존 시나리오가 있으면
    통째로 덮는다** — 손으로 고친 것이 있다면 먼저 챙겨라.
    """
    state = get_session()
    mod, err = _lazy_import("wdpipeline.scenario")
    if mod is None:
        return error_envelope(
            state, "PIPELINE_UNAVAILABLE",
            f"wdpipeline.scenario를 불러올 수 없다: {err}",
            "wdpipeline 모듈이 아직 구현 중일 수 있다. 구현 완료 후 다시 호출하라.",
        )
    engine = _engine()
    try:
        meta, turns = engine.store.load(meeting_id)
    except FileNotFoundError as exc:
        return error_envelope(
            state, "NOT_FOUND", str(exc), "meeting_start가 반환한 meeting_id를 사용하라."
        )
    rid = run_id or state.ledger(meeting_id).run_id
    if rid and _closed_to_caller(run_ids=[rid]):
        # 회의가 물고 있던 run(run_id 를 안 줬을 때)도 본다 — 이 고침 전에 열린 주인 없는 회의가 주인 있는 run 을 물 수 있다
        return error_envelope(
            state, "NOT_FOUND", "해당 run 을 찾을 수 없다.",
            "웹에서 신원과 함께 만든 실행은 그 주인만 다룬다 — 웹 콘솔에서 이어가라.",
        )
    if not rid:
        return error_envelope(
            state, "RUN_REQUIRED",
            "이 회의에 연결된 run이 없다. run_id를 명시하라.",
            "report_ingest → report_fragmentize로 만든 run_id를 넘겨라.",
        )
    run_dir = _run_dir(rid)
    norm_path = run_dir / "report.norm.json"
    if not norm_path.is_file():
        return error_envelope(
            state, "RUN_NOT_FOUND", f"report.norm.json 없음: {norm_path}",
            "report_ingest를 먼저 호출해 run을 만들어라.",
        )
    try:
        fragments = _load_fragments(rid)
    except (FileNotFoundError, ValueError) as exc:
        return error_envelope(
            state, "RUN_NOT_FOUND", str(exc), "report_fragmentize를 먼저 호출하라."
        )
    norm = json.loads(norm_path.read_text(encoding="utf-8"))

    decisions = [
        a.content for t in turns for a in t.artifacts if a.type is ArtifactType.decision
    ]
    patches = [
        a.content for t in turns for a in t.artifacts if a.type is ArtifactType.scenario_patch
    ]
    try:
        # 회의가 고른 포맷으로 조립한다. 종전에는 ledger.format_id 를 브리핑 인용에만
        # 쓰고 조립에는 넘기지 않아, 어떤 포맷을 골라도 산출은 기본 포맷이었다.
        from wdpipeline.format import DEFAULT_FORMAT_ID

        fmt = state.ledger(meeting_id).format_id or DEFAULT_FORMAT_ID
        doc = mod.assemble_demo_scenario(norm, fragments, fmt)
        doc = doc.model_copy(
            update={"meta": doc.meta.model_copy(update={"meeting_id": meeting_id})}
        )
        errors = mod.validate_scenario(doc, modules_root())
    except Exception as exc:
        return error_envelope(state, "SCENARIO_FAILED", f"{type(exc).__name__}: {exc}")
    scenario_path = run_dir / "scenario.json"
    scenario_path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    data = ScenarioBuildOut(
        meeting_id=meeting_id,
        run_id=rid,
        scenario_path=str(scenario_path),
        core_message=doc.meta.core_message,
        duration_sec=doc.meta.duration_sec,
        scene_count=len(doc.scenes),
        scenes=[SceneBrief(name=s.name, dur=s.dur, tpl=s.tpl) for s in doc.scenes],
        validation_errors=list(errors),
        meeting_decisions=decisions,
        scenario_patches=len(patches),
    )
    return ok_envelope(state, data.model_dump(mode="json"), scenario_built_instructions(list(errors)))


# ── 렌더 툴 2종 ───────────────────────────────────────────────────────


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=True,
))
@_block_owned
def render_submit(
    scenario_path: Annotated[str | None, Field(
        description="ScenarioDoc JSON 경로(data/pipeline/{run_id}/scenario.json). "
                    "build_dir 와 둘 중 하나는 있어야 한다.")] = None,
    targets: Annotated[list[RenderTargetArg] | None, Field(
        description="낼 산출물. 비우거나 주지 않으면 ['video'] 다.", max_length=5)] = None,
    build_dir: Annotated[str | None, Field(
        description="기성 렌더 패키지 디렉터리(data/build/{slug}). entry 와 함께 쓴다.")] = None,
    entry: Annotated[str | None, Field(
        description="build_dir 안의 엔트리 html 이름. 기본은 index.html 이다.")] = None,
    fps: Annotated[int | None, Field(
        description="영상 프레임레이트(초당 프레임). 기본은 configs/render.toml 값이다.",
        ge=1, le=120)] = None,
    run_dir: Annotated[str | None, Field(
        description="문서 타깃(html·pdf·docx)이 쓰는 실행 디렉터리. scenario_path 를 주면 "
                    "그 상위를 자동으로 쓴다.")] = None,
    doc_style: Annotated[DocStyleArg, Field(description="문서 타깃의 글 꼴.")] = "report",
    pptx_mode: Annotated[PptxModeArg, Field(
        description="hybrid 는 글자를 편집할 수 있게, image 는 화면 그대로 그림 한 장으로 낸다.")] = "hybrid",
    pptx_verify: Annotated[bool, Field(
        description="hybrid 좌표 검증 — 숨긴 글자가 텍스트박스에 덮이는지 실측한다. 캡처가 2배 든다.")] = False,
    narration: Annotated[bool, Field(
        description="VoiceRecorder 로 내레이션을 합성해 실측 길이로 씬을 다시 잡고 먹싱한다. "
                    "네트워크가 필요하고 video 타깃이 있어야 한다.")] = False,
) -> dict:
    """렌더 잡을 등록한다 — 백그라운드 스레드가 (필요 시) 빌드 후 산출물을 export 한다.

    scenario_path(ScenarioDoc JSON) 또는 build_dir(기성 렌더 패키지 + entry) 중 하나를 넘겨라.
    targets 기본 ["video"], 허용 값 video/pptx/html/pdf/docx.
      · video·pptx — 씬을 렌더/캡처한 영상·슬라이드
      · html·pdf·docx — 같은 심의에서 나온 **읽는 문서**(본문=narration, 삽화=씬 스틸,
        표=structured, 부록=회의록 결정·미해결 쟁점). doc_style 은 report|brief|memo.
        문서는 run_dir(data/pipeline/{run_id})가 필요하다 — scenario_path 로 제출하면
        그 상위 디렉터리를 자동으로 쓴다.
    narration=True 면 VoiceRecorder 로 씬 내레이션을 합성해 실측 길이로 씬 dur 를 다시 잡고
    (scenario 파일에도 반영) 영상에 음성·자막을 먹싱한다. video 타깃이 있어야 한다.
    결과의 detail.narration 에 drift 요약·경고(늘이기 한계 초과·긴 무음)가 담긴다.
    상태는 data/render_jobs/{job_id}.json에 기록되며 render_status로 폴링한다.
    """
    state = get_session()
    targets = targets or ["video"]
    if narration and "video" not in targets:
        return error_envelope(
            state, "INVALID_INPUT", "narration 은 video 타깃이 있어야 한다",
            "targets 에 video 를 넣거나 narration 을 끄라.",
        )
    if pptx_mode not in PPTX_MODES:
        return error_envelope(
            state, "INVALID_INPUT", f"알 수 없는 pptx_mode: {pptx_mode}",
            f"쓸 수 있는 값: {', '.join(PPTX_MODES)} "
            "(hybrid=글자 편집 가능, image=화면 그대로 그림 한 장)",
        )
    if doc_style not in DOC_STYLES:
        return error_envelope(
            state, "INVALID_INPUT", f"알 수 없는 doc_style: {doc_style}",
            f"doc_style 은 {list(DOC_STYLES)} 중 하나다.",
        )
    bad = [t for t in targets if t not in RENDER_TARGETS]
    if bad:
        return error_envelope(
            state, "INVALID_TARGETS", f"지원하지 않는 target: {bad}",
            f"targets는 {list(RENDER_TARGETS)}의 부분집합이다.",
        )
    if bool(scenario_path) == bool(build_dir):
        return error_envelope(
            state, "INVALID_INPUT",
            "scenario_path와 build_dir 중 정확히 하나를 지정해야 한다.",
            "시나리오에서 빌드하려면 scenario_path, 기성 빌드를 렌더하려면 build_dir+entry.",
        )
    if scenario_path:
        sp = Path(scenario_path)
        if not sp.is_file():
            return error_envelope(
                state, "FILE_NOT_FOUND", f"scenario 파일 없음: {sp}",
                "scenario_build가 반환한 scenario_path를 사용하라.",
            )
        # 잡 실패를 미루지 않는다 — 빌더 가용성과 문서 유효성을 접수 시점에 검사
        mod, err = _lazy_import("wdpipeline.build")
        if mod is None:
            return error_envelope(
                state, "PIPELINE_UNAVAILABLE",
                f"wdpipeline.build를 불러올 수 없다: {err}",
                "wdpipeline 모듈이 아직 구현 중일 수 있다. build_dir 경로로는 렌더가 가능하다.",
            )
        from wdcore.models.scenario import ScenarioDoc

        try:
            ScenarioDoc.model_validate_json(sp.read_text(encoding="utf-8"))
        except ValidationError as exc:
            return error_envelope(
                state, "INVALID_SCENARIO", str(exc), "scenario_build로 유효한 문서를 다시 만들어라."
            )
    else:
        bd = Path(build_dir)
        if not bd.is_dir():
            return error_envelope(state, "BUILD_DIR_NOT_FOUND", f"빌드 디렉터리 없음: {bd}")
        if entry is None:
            candidates = sorted(bd.glob("*.dc.html")) or [bd / "index.html"]
            if not candidates[0].is_file():
                return error_envelope(
                    state, "ENTRY_NOT_FOUND",
                    f"엔트리 HTML을 찾지 못했다: {bd}",
                    "entry에 빌드 디렉터리 기준 엔트리 파일명을 명시하라.",
                )
            entry = candidates[0].name
        elif not (bd / entry).is_file():
            return error_envelope(state, "ENTRY_NOT_FOUND", f"엔트리 없음: {bd / entry}")
    job = jobs.submit_render_job(
        targets=targets, scenario_path=scenario_path, build_dir=build_dir, entry=entry, fps=fps,
        run_dir=run_dir, doc_style=doc_style,
        pptx_mode=pptx_mode, pptx_verify=pptx_verify, narration=narration,
    )
    data = RenderSubmitOut(
        job_id=job.job_id,
        status=job.status,
        targets=job.targets,
        job_path=str(jobs.job_path(job.job_id)),
    )
    return ok_envelope(state, data.model_dump(mode="json"), render_submitted_instructions(job.job_id))


def _artifact_urls(job) -> dict[str, str]:
    """산출물별 열람 URL — 파일 경로만으로는 챗·브라우저에서 볼 수 없어 함께 돌려준다.

    앞에 붙는 $ROOT_PATH 는 런처가 주는 서브패스(예: /apps/web_design_agents)다. 그래서
    반환값을 그대로 마크다운 링크로 쓰면 포털 오리진에서 열리고(세션 쿠키 실림) 챗은
    영상 링크를 인라인 플레이어로 렌더한다. ROOT_PATH 가 없으면(로컬 직접 실행) 루트 기준.
    """
    root = (os.environ.get("ROOT_PATH") or "").rstrip("/")
    return {
        kind: f"{root}/api/render_jobs/{job.job_id}/download/{kind}"
        for kind in (job.outputs or {})
        if kind in ("video", "pptx", *DOC_TARGETS)
    }


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def render_status(
    job_id: Annotated[str, Field(
        description="render_submit 이 돌려준 잡 id.", min_length=1)],
) -> dict:
    """렌더 잡이 어디까지 왔는지, 산출물이 어디 있는지 조회한다.

    render_submit 이 백그라운드로 돌리므로 그 뒤 이 도구로 따라본다. 끝날 때까지
    되풀이해 부르면 된다 — 읽기 전용이라 몇 번 불러도 잡에 영향이 없다.

    돌려주는 것 — 상태(queued · building · rendering · done · failed) · 요청한 타깃과
    실제로 나온 산출물의 경로 · 내려받기 URL · 실패했으면 그 사유. 상태의 진실은
    data/render_jobs/{job_id}.json 이고 이 도구는 그 파일을 읽는다.
    """
    state = get_session()
    job = jobs.read_job(job_id)
    # 확인된 주인이 MCP 로 렌더를 맡길 수 있게 되면(W-18) 주인 있는 run 위의 잡이 생긴다 — 잡 id 만으로
    # 남의 경로 · 산출물 주소를 보여 주지 않는다(W-4). 없는 잡과 같은 답이다.
    if job is None or _closed_to_caller(paths=[job.scenario_path, job.build_dir, job.run_dir,
                                               *(job.outputs or {}).values()]):
        return error_envelope(
            state, "NOT_FOUND", f"렌더 잡 없음: {job_id}",
            "render_submit이 반환한 job_id를 사용하라.",
        )
    data = {**job.model_dump(mode="json"), "urls": _artifact_urls(job)}
    return ok_envelope(state, data, render_status_instructions(job.status))


# ── QA 툴 1종 (wdqa 지연 import — 병렬 개발 계약) ─────────────────────


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_block_owned
def qa_run(
    build_path: Annotated[str, Field(
        description="게이트를 돌릴 렌더 패키지 디렉터리(data/build/{slug}).", min_length=1)],
    gates: Annotated[list[GateNameArg] | None, Field(
        description="돌릴 게이트. 번호·이름 둘 다 받는다. 비우면 일곱 전부 돈다.",
        max_length=7)] = None,
    scenario_path: Annotated[str | None, Field(
        description="데이터 게이트(1·2)가 볼 ScenarioDoc JSON 경로. 없으면 그 둘을 건너뛴다.")] = None,
) -> dict:
    """렌더 패키지에 품질 게이트 일곱을 돌려 산출물이 쓸 만한지 판정한다.

    빌드를 마친 뒤, 영상·슬라이드로 내보내기 전에 부른다. 무엇을 보는지 — ①매핑
    ②길이(내레이션 대 씬 길이) ③대비 ④최소 글자 크기 ⑤오버플로(자기 상자 넘침 ·
    스테이지 이탈 · safe margin · 형제 글자 겹침 · 부모 상자 이탈) ⑥결정성 ⑦경계 프레임.
    gates 로 일부만 고를 수 있다.

    돌려주는 것 — passed 와 위반 목록(게이트 번호 · 규칙 · 씬 · 심각도 · 설명). error 가
    하나라도 있으면 passed 는 false 다. warning 은 막지 않는다. 리포트는
    data/qa_reports/ 에 남고 지식카드로 등록돼 다음 심의의 인용 근거가 된다.

    **통과가 "문제없다" 는 뜻은 아니다** — 게이트가 받은 적 없는 질문에는 답하지 않는다.
    """
    state = get_session()
    mod, err = _lazy_import("wdqa.gates")
    if mod is None:
        return error_envelope(
            state, "QA_UNAVAILABLE",
            f"wdqa.gates를 불러올 수 없다: {err}",
            "wdqa 모듈이 아직 구현 중일 수 있다. 구현 완료 후 다시 호출하라.",
        )
    bd = Path(build_path)
    if not bd.is_dir():
        return error_envelope(state, "BUILD_DIR_NOT_FOUND", f"빌드 디렉터리 없음: {bd}")
    scenario: dict | None = None
    if scenario_path:
        sp = Path(scenario_path)
        if not sp.is_file():
            return error_envelope(state, "FILE_NOT_FOUND", f"scenario 파일 없음: {sp}")
        scenario = json.loads(sp.read_text(encoding="utf-8"))
    try:
        report = mod.run_gates(bd, scenario=scenario, gates=gates)
    except Exception as exc:
        return error_envelope(state, "QA_FAILED", f"{type(exc).__name__}: {exc}")
    data = QaRunOut(
        build_path=str(bd),
        gates=gates,
        passed=bool(report.get("passed")),
        results=[QaGateResult.model_validate(r) for r in report.get("results", [])],
    )
    return ok_envelope(state, data.model_dump(mode="json"), qa_instructions(data.passed))


# ── 씬 툴 4종 (핀포인트 수정 — PLAN §5.9, wdweb.scenes/wdpipeline.patch 지연 import) ──


def _scene_run_paths(run_id: str) -> tuple[Path | None, Path | None, dict | None]:
    """run_id → (build_dir, scenario_path, 웹 원장 run|None).

    웹 콘솔 원장(data/web_runs)을 우선 조회하고, 없으면 MCP 파이프라인 run
    (data/pipeline/{run_id})으로 폴백한다 — 두 경로 모두 scenario.json 이 진실이다.
    """
    webruns, _err = _lazy_import("wdweb.runs")
    if webruns is not None:
        try:
            web_run = webruns.read_run(run_id)
        except Exception:  # noqa: BLE001 — 원장 조회 실패는 파이프라인 폴백으로
            web_run = None
        if web_run is not None:
            scen = webruns.data_dir() / "pipeline" / run_id / "scenario.json"
            bd = (
                Path(web_run["build_dir"])
                if web_run.get("build_dir")
                else webruns.data_dir() / "build" / web_run["slug"]
            )
            return bd, scen, web_run
    scen = _run_dir(run_id) / "scenario.json"
    if scen.is_file():
        return get_settings().data_dir / "build" / run_id, scen, None
    return None, None, None


def _ensure_scene_build(bd: Path, scen_path: Path) -> tuple[Path | None, str | None]:
    """빌드 산출물이 없거나 시나리오보다 낡았으면 재빌드한다. (엔트리 경로, 오류)."""
    entry = bd / "index.html"
    if entry.is_file() and entry.stat().st_mtime >= scen_path.stat().st_mtime:
        return entry, None
    mod, err = _lazy_import("wdpipeline.build")
    if mod is None:
        return None, f"wdpipeline.build 를 불러올 수 없다: {err}"
    from wdcore.models.scenario import ScenarioDoc

    try:
        doc = ScenarioDoc.model_validate_json(scen_path.read_text(encoding="utf-8"))
        return Path(mod.build_render_package(doc, bd)), None
    except Exception as exc:  # noqa: BLE001 — 빌드 실패는 봉투로 강등
        return None, f"{type(exc).__name__}: {exc}"


def _scene_ctx(state, run_id: str):
    """씬 툴 공용 전처리 — (build_dir, scenario_path, web_run, 오류 봉투|None)."""
    bd, scen, web_run = _scene_run_paths(run_id)
    if bd is None or scen is None or not scen.is_file():
        return None, None, None, error_envelope(
            state, "RUN_NOT_FOUND", f"run 을 찾지 못했다: {run_id}",
            "웹 콘솔 실행(wr-*) 또는 scenario_build 를 마친 파이프라인 run_id 를 넘겨라.",
        )
    mod, err = _lazy_import("wdweb.scenes")
    if mod is None:
        return None, None, None, error_envelope(
            state, "SCENES_UNAVAILABLE", f"wdweb.scenes 를 불러올 수 없다: {err}",
            "wdweb 모듈이 아직 구현 중일 수 있다. 구현 완료 후 다시 호출하라.",
        )
    _entry, berr = _ensure_scene_build(bd, scen)
    if berr:
        return None, None, None, error_envelope(state, "BUILD_FAILED", berr)
    return bd, scen, web_run, None


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=False, openWorldHint=False,
))
def approval_record(
    point: Annotated[ApprovalPointArg, Field(description="사람이 개입하는 다섯 지점 중 하나.")],
    subject: Annotated[str, Field(
        description="무엇에 대한 승인인지 — 회의 id·실행 id·포맷 id 처럼 되짚을 수 있는 값.",
        min_length=1, max_length=120)],
    reason: Annotated[str, Field(
        description="까닭. 승인이면 비울 수 없다 — 이유 없는 승인은 나중에 아무도 되짚을 수 "
                    "없다. 비우면 본문이 까닭을 담은 오류 봉투를 돌려준다.")],
    by: Annotated[str, Field(description="승인한 사람. 비우면 호출자 신원을 쓴다.")] = "",
    decision: Annotated[ApprovalDecisionArg, Field(description="승인인지 거절인지.")] = "approve",
) -> dict:
    """사람이 결재해야 하는 다섯 지점의 승인·거절을 원장에 남긴다.

    참가자 확정 · 시나리오 확정 · 내보내기 · 액션아이템 · 골든 등록 — 기계가 혼자
    정하면 안 되는 자리다. 현재 무엇이 막혀 있는지는 approval_status 로 읽는다.

    **까닭(reason)을 비우지 마라.** 이유 없는 승인은 나중에 아무도 되짚을 수 없어서
    원장에 남겨도 쓸모가 없다. 승인에는 본문이 비어 있으면 거절한다.

    돌려주는 것 — 남긴 기록(지점 · 대상 · 결정 · 사유 · 시각)과 저장 경로. 원장은
    덧붙이기만 하므로 같은 대상에 기록이 쌓이고 마지막 것이 현재 상태다.
    """
    state = get_session()
    mod, err = _lazy_import("wdcore.approvals")
    if mod is None:
        return error_envelope(state, "APPROVALS_UNAVAILABLE", str(err))
    try:
        a = mod.Approval(point=point, subject=subject, reason=reason,
                         by=by, decision=decision)
    except ValueError as exc:
        return error_envelope(
            state, "INVALID_INPUT", str(exc),
            "지점: " + ", ".join(f"{k}({v.split(' — ')[0]})" for k, v in mod.HITL_POINTS.items()),
        )
    store = mod.ApprovalStore(get_settings().data_dir / "approvals")
    path = store.record(a)
    return ok_envelope(
        state, {"point": a.point, "subject": a.subject, "decision": a.decision,
                "reason": a.reason, "at": a.at, "path": str(path)},
        "기록됐다. approval_status 로 확인하고, 막힌 항목이 있으면 사유를 해소한 뒤 다시 기록하라.",
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def approval_status(
    point: Annotated[ApprovalPointArg | None, Field(
        description="이 지점만 추린다. 비우면 전 지점을 본다.")] = None,
    subject: Annotated[str, Field(
        description="이 대상만 추린다. 비우면 전 대상을 본다.", max_length=120)] = "",
) -> dict:
    """사람 개입 지점(HITL) 다섯 곳의 승인·거절 이력을 조회한다.

    "이 산출물을 내보내도 되는가" 처럼 사람의 결재가 필요한 자리가 막혀 있는지 볼 때
    쓴다. 새 결재를 남기는 것은 approval_record 다 — 이 도구는 읽기만 한다.

    돌려주는 것 — 지점별 기록 수와 **거절로 막힌 항목** 목록. point·subject 를 주면
    그만 추린다. 원장은 덧붙이기만 하므로 같은 대상에 여러 기록이 쌓일 수 있고,
    마지막 기록이 현재 상태다.
    """
    state = get_session()
    mod, err = _lazy_import("wdcore.approvals")
    if mod is None:
        return error_envelope(state, "APPROVALS_UNAVAILABLE", str(err))
    if point and point not in mod.HITL_POINTS:
        return error_envelope(state, "INVALID_INPUT", f"알 수 없는 지점: {point}",
                              f"쓸 수 있는 지점: {', '.join(mod.HITL_POINTS)}")
    store = mod.ApprovalStore(get_settings().data_dir / "approvals")
    if point and subject:
        a = store.latest(point, subject)
        data = {"point": point, "subject": subject,
                "approved": store.is_approved(point, subject),
                "latest": (a.__dict__ if a else None)}
    else:
        data = {
            "unattended": mod.unattended_mode(),
            "points": {k: {"why": v, "records": len(list((store.root / k).glob("*.json")))}
                       for k, v in mod.HITL_POINTS.items()},
            "blocked": store.pending(point or None),
        }
    return ok_envelope(state, data, "막힌 항목은 사유를 해소해야 진행된다.")


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def metrics_report() -> dict:
    """이 플랫폼이 나아지고 있는지 한 화면으로 본다 — 게이트 통과율·재사용률·토큰 추이.

    한 산출물의 품질이 아니라 **흐름**을 보는 도구다. 특정 산출물의 판정은 qa_run 이다.

    왜 1회차 통과율인가 — 고칠 때까지 다시 돌리면 전체 통과율은 1 에 수렴해 아무것도
    말해 주지 않는다. 처음에 통과했는가만 센다. 모듈 재사용률이 목표선(80%) 아래면
    그만큼 기존 자산 대신 창작 모드가 발동했다는 뜻이다.

    돌려주는 것 — 게이트 1회차 통과율 · 모듈 재사용률과 목표선 · 심의 토큰 추이.
    인자가 없고 읽기 전용이다.
    """
    state = get_session()
    mod, err = _lazy_import("wdqa.metrics")
    if mod is None:
        return error_envelope(state, "QA_UNAVAILABLE", f"wdqa.metrics 를 불러올 수 없다: {err}")
    try:
        data = mod.collect_metrics(get_settings().data_dir)
    except Exception as exc:  # noqa: BLE001
        return error_envelope(state, "METRICS_FAILED", f"{type(exc).__name__}: {exc}")
    r = data["module_reuse"]
    hint = ("재사용률이 목표선 아래다 — 창작 모드가 그만큼 발동했다. 새 모듈이 필요했던 "
            "실행을 보고 in_scope 를 넓힐지 판단하라."
            if r.get("meets_target") is False else
            "재사용률이 목표선 위다. 게이트 1회차 통과율이 떨어지면 픽스처·규칙을 늘려라.")
    return ok_envelope(state, data, hint)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def format_list() -> dict:
    """만들 수 있는 **장르**의 정본 목록 — 어떤 골격으로 발표자료를 낼지 고르는 자리다.

    meeting_start 의 format_id 와 scenario_build 의 조립 골격이 여기서 나온다. 씬 하나하나의
    템플릿을 보려면 module_list 를 쓴다 — 이 도구는 그보다 윗단(씬 역할의 순서)이다.

    돌려주는 것 — 포맷마다 id · 무대 크기 · 골격(역할 순서) · 상태 · 골든 산출물.
    status 가 active 면 심의를 거쳐 회귀선(골든)을 가진 장르이고, draft 면 아직 심의 전
    초안이다 — 쓸 수는 있지만 품질을 보증하지 않는다.
    """
    state = get_session()
    mod, err = _lazy_import("wdpipeline.format")
    if mod is None:
        return error_envelope(
            state, "PIPELINE_UNAVAILABLE", f"wdpipeline.format 를 불러올 수 없다: {err}",
            "설치 상태를 확인하라.",
        )
    rows = mod.format_catalog()
    return ok_envelope(
        state, {"count": len(rows), "formats": rows},
        "포맷 카탈로그다. id 를 meeting_start 의 format_id 로 넘기면 그 골격으로 조립된다.",
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def module_list(
    kind: Annotated[ModuleKindArg | None, Field(
        description="이 종류만 추린다. 비우면 전부 돌려준다.")] = None,
    limit: Annotated[int, Field(
        description="돌려줄 모듈 수의 최대치. 잘리면 truncated·total 로 밝힌다.",
        ge=1, le=200)] = 60,
) -> dict:
    """씬을 무엇으로 채울 수 있는지의 정본 목록 — 템플릿·은유·테마 카탈로그다.

    scenario_patch 로 씬의 tpl 을 갈아끼울 때 고를 수 있는 값을 여기서 본다. 장르(씬 역할의
    순서)를 고르는 것은 한 단 위의 format_list 다. 심의 중에는 브리핑이 축약 인덱스를
    1회만 싣고 말므로, 회의 밖에서 다시 보려면 이 도구를 쓴다.

    돌려주는 것 — 모듈마다 id · 종류 · 한 줄 설명 · 쓰이는 자리. kind 로 한 종류만 추린다.
    목록이 길어 잘릴 수 있고, 잘렸으면 truncated·total 로 밝힌다.
    """
    state = get_session()
    index = _load_module_index()
    rows = [m.model_dump(mode="json") for m in index]
    if kind:
        rows = [r for r in rows if r.get("type") == kind]
        if not rows:
            kinds = sorted({str(m.type) for m in index})
            return error_envelope(
                state, "NO_SUCH_KIND", f"해당 종류의 모듈이 없다: {kind}",
                f"쓸 수 있는 kind: {', '.join(kinds)}",
            )
    total = len(rows)
    rows = rows[: max(1, int(limit))]
    truncated = total > len(rows)
    hint = "모듈 카탈로그다. id 를 scenario_patch 의 set_tpl 대상이나 씬 조립의 tpl 로 쓴다."
    if truncated:
        hint += (f" 전체 {total}건 중 {len(rows)}건만 실었다 — kind 로 추리거나 limit 을 올려라.")
    return ok_envelope(
        state,
        {"count": len(rows), "total": total, "truncated": truncated,
         "kind": kind, "modules": rows},
        hint,
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def meeting_list(
    limit: Annotated[int, Field(
        description="돌려줄 회의 수의 최대치. 최근 것부터 센다.", ge=1, le=200)] = 20,
) -> dict:
    """저장된 심의를 최신순으로 훑는다 — 어떤 회의가 있었는지 찾는 입구다.

    회의 id 를 모를 때 여기서 찾아 meeting_status(진행 상황) · meeting_minutes(폐회한
    회의록) 로 넘어간다. 회의를 새로 여는 것은 meeting_start 다.

    돌려주는 것 — 회의마다 id · 유형 · 주제 · 상태 · 생성시각. limit 로 자르며 기본 20,
    최대 200 이다. 잘렸으면 truncated·total 로 밝힌다. 남의 주인 있는 회의는 목록에
    나오지 않는다.
    """
    state = get_session()
    metas = _engine().store.list_meetings()
    rows = [json.loads(m.model_dump_json()) for m in metas]
    rows.sort(key=lambda m: m.get("created_at") or "", reverse=True)
    # 잘랐으면 잘랐다고 밝힌다(계약 C8) — 109건 중 20건만 주면서 count 20 만 적으면
    # 받는 쪽은 전부 본 줄 안다. 조용한 절단은 거짓이다.
    total = len(rows)
    rows = rows[: max(1, int(limit))]
    truncated = total > len(rows)
    hint = "심의 목록이다. meeting_status 로 진행 현황을, meeting_minutes 로 회의록을 읽어라."
    if truncated:
        hint += f" 전체 {total}건 중 최신 {len(rows)}건만 실었다 — 더 보려면 limit 을 올려라."
    return ok_envelope(
        state,
        {"count": len(rows), "total": total, "truncated": truncated, "meetings": rows},
        hint,
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
def meeting_minutes(meeting_id: _MeetingId) -> dict:
    """폐회한 심의의 회의록 원문(마크다운)을 그대로 돌려준다.

    심의가 무슨 말을 주고받아 그 결론에 닿았는지 읽어야 할 때 쓴다. 진행 중인 회의의
    현재 상태만 알고 싶으면 meeting_status 를, 어떤 회의들이 있는지 훑으려면
    meeting_list 를 쓴다 — 이 도구는 **폐회한 회의에만** 쓸 수 있다.

    돌려주는 것 — meeting_id · 회의록 파일 경로 · 본문 전체(markdown). 본문은 턴 수에
    비례해 길어진다(20턴 심의가 4~6천 자). 폐회 전에 부르면 NOT_CLOSED 오류 봉투가 온다.
    """
    state = get_session()
    try:
        d = _engine().store.find_dir(meeting_id)
    except (FileNotFoundError, ValueError) as exc:
        # 회의 id 를 싣지 않는다 — 실으면 세션 요약이 그 회의의 원장(연결된 실행 id · 전달 기록)을 붙인다. 남의 회의(주인 있는)는
        # 없는 회의와 같은 답이어야 한다(다른 회의 도구도 없음 오류에는 싣지 않는다)
        return error_envelope(state, "NOT_FOUND", str(exc),
                              "meeting_list 로 저장된 회의 id 를 확인하라.")
    path = d / "minutes.md"
    if not path.is_file():
        return error_envelope(
            state, "MINUTES_NOT_READY", "회의록이 아직 없다 — 폐회 전이다.",
            "meeting_close 를 먼저 호출하라.", meeting_id,
        )
    return ok_envelope(
        state,
        {"meeting_id": meeting_id, "path": str(path),
         "markdown": path.read_text(encoding="utf-8")},
        "회의록이다. 결정·미해결 쟁점이 문서 부록과 시나리오 근거의 원천이다.",
        meeting_id,
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_block_owned
def scene_list(run_id: _RunId) -> dict:
    """한 실행의 씬을 쭉 훑는다 — 어디를 고칠지 찾는 입구다.

    scenario_build 뒤에 부른다. 여기서 고칠 씬의 name 을 찾아 scene_still(한 장면을 눈으로)
    · scene_html(움직임까지) 로 확인하고 scenario_patch 로 고친다. 시나리오를 통째로 다시
    짜려면 scenario_build 다.

    돌려주는 것 — 씬마다 name · 템플릿 · 길이(초) · 내레이션 · 스틸 시각 · 데이터 요약.
    데이터 요약은 앞부분만 잘라 싣는다(전문이 필요하면 scene_html 의 self 모드를 쓴다).
    """
    state = get_session()
    bd, _scen, _web, err = _scene_ctx(state, run_id)
    if err:
        return err
    scenes_mod, _ = _lazy_import("wdweb.scenes")
    try:
        rows = scenes_mod.list_scenes(bd)
    except Exception as exc:  # noqa: BLE001
        return error_envelope(state, "SCENE_LIST_FAILED", f"{type(exc).__name__}: {exc}")
    data = SceneListOut(
        run_id=run_id, build_dir=str(bd), count=len(rows),
        scenes=[SceneInfo.model_validate(r) for r in rows],
    )
    return ok_envelope(
        state, data.model_dump(mode="json"),
        "씬 목록이다. 수정 대상 씬을 특정했으면 scene_html(자립형)으로 화면을 확인하거나 "
        "scenario_patch 의 ops(set_data/set_narration/set_dur/set_tpl/set_stills/reorder/"
        "remove_scene/insert_scene)로 핀포인트 수정하라.",
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_block_owned
def scene_html(
    run_id: _RunId,
    scene: Annotated[str, Field(
        description="씬 이름. scene_list 가 돌려준 name 을 그대로 쓴다.", min_length=1)],
    mode: Annotated[SceneHtmlModeArg, Field(
        description="self 는 JS·토큰·데이터·폰트를 전부 인라인한 자립형 한 파일(수 MB, "
                    "file:// 로도 열린다). light 는 빌드 자원을 상대경로로 참조하는 경량판이다.")] = "self",
    still: Annotated[float | None, Field(
        description="이 시각(초)에서 정지시킨다. 비우면 씬이 돈다.", ge=0)] = None,
) -> dict:
    """씬 하나만 도는 HTML 을 만들어 경로를 돌려준다 — 움직임까지 눈으로 보는 길이다.

    한 장면만 보면 되면 더 가벼운 scene_still(PNG)을 쓴다. 이 도구는 **애니메이션·전환을
    봐야 할 때** 쓴다.

    mode 고르는 법 — self(기본)는 JS·토큰·데이터·폰트를 전부 안에 넣은 자립형 한 파일이라
    `file://` 로도 열리고 첨부·임베드가 된다(대신 수 MB). light 는 빌드 폴더의 자원을
    상대경로로 참조하는 경량판이라 그 폴더를 서빙할 때만 열린다.

    돌려주는 것 — html_path 와 파일 크기. still 에 시각(초)을 주면 그 지점에서 정지한다.
    """
    state = get_session()
    if mode not in ("light", "self"):
        return error_envelope(state, "INVALID_MODE", f"mode 는 light|self 다: {mode!r}")
    bd, _scen, _web, err = _scene_ctx(state, run_id)
    if err:
        return err
    scenes_mod, _ = _lazy_import("wdweb.scenes")
    try:
        html = scenes_mod.scene_entry_html(bd, scene, still=still, mode=mode)
    except KeyError as exc:
        return error_envelope(state, "SCENE_NOT_FOUND", str(exc.args[0]),
                              "scene_list 로 씬 이름을 확인하라.")
    except Exception as exc:  # noqa: BLE001
        return error_envelope(state, "SCENE_HTML_FAILED", f"{type(exc).__name__}: {exc}")
    out = bd / f"scene-{scenes_mod.safe_name(scene)}.{mode}.html"
    out.write_text(html, encoding="utf-8")
    data = SceneHtmlOut(
        run_id=run_id, scene=scene, mode=mode, still=still,
        html_path=str(out), size_bytes=out.stat().st_size,
    )
    if mode == "self":
        instr = (
            "자립형 씬 html 을 저장했다. 필요하면 Read 로 열어 구조를 확인하고, 사용자에게는 "
            "html_path 를 전달하라 — http 서빙 없이 브라우저(file:// 포함)에서 바로 열린다."
        )
    else:
        instr = (
            "경량 씬 html 을 빌드 디렉터리에 저장했다. 빌드 상대 자원을 참조하므로 "
            "빌드 디렉터리를 http 로 서빙한 상태에서 열어야 한다 (file:// 불가)."
        )
    return ok_envelope(state, data.model_dump(mode="json"), instr)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_block_owned
def scene_still(
    run_id: _RunId,
    scene: Annotated[str, Field(
        description="씬 이름. scene_list 가 돌려준 name 을 그대로 쓴다.", min_length=1)],
    t: Annotated[float | None, Field(
        description="캡처할 시각(초). 비우면 그 씬의 대표 스틸 시각을 쓴다.", ge=0)] = None,
) -> dict:
    """씬 한 장면을 PNG 로 캡처해 파일 경로를 돌려준다 — 화면을 **눈으로** 확인하는 길이다.

    조립 결과(JSON)가 맞아도 화면이 틀릴 수 있다. 자리를 옮기거나 자수를 바꾼 뒤에는 이
    도구로 떠서 봐야 안다. 움직임까지 보려면 scene_html(브라우저에서 여는 자립형 한 파일),
    씬 목록부터 찾으려면 scene_list 를 쓴다.

    돌려주는 것 — png_path 와 파일 크기. 포맷 스펙의 stage 원척(예 1920×1080)이고
    scene-data 기준으로 캐시되므로 같은 데이터면 다시 캡처하지 않는다. t 를 비우면 그 씬의
    대표 스틸 시각을 쓴다.
    """
    state = get_session()
    bd, _scen, web_run, err = _scene_ctx(state, run_id)
    if err:
        return err
    scenes_mod, _ = _lazy_import("wdweb.scenes")
    entry = (web_run or {}).get("entry") or "index.html"
    try:
        path = scenes_mod.scene_still_png(bd, scene, t=t, entry=entry)
    except KeyError as exc:
        return error_envelope(state, "SCENE_NOT_FOUND", str(exc.args[0]),
                              "scene_list 로 씬 이름을 확인하라.")
    except Exception as exc:  # noqa: BLE001
        return error_envelope(state, "SCENE_STILL_FAILED", f"{type(exc).__name__}: {exc}")
    data = SceneStillOut(
        run_id=run_id, scene=scene, t=t, png_path=str(path), size_bytes=path.stat().st_size,
    )
    return ok_envelope(
        state, data.model_dump(mode="json"),
        "씬 스틸 PNG 를 저장했다. png_path 를 Read 로 열어 눈으로 확인하라 "
        "(Claude 는 이미지를 볼 수 있다). 문제가 보이면 scenario_patch 로 고쳐라.",
    )


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False,
    idempotentHint=True, openWorldHint=False,
))
@_block_owned
def scenario_revise(
    run_id: _RunId,
    slug: Annotated[str, Field(
        description="빌드 슬러그. 비우면 run_id 를 그대로 쓴다.", max_length=80)] = "",
) -> dict:
    """사람이 손으로 고친 시나리오가 마지막 빌드와 무엇이 다른지 대조해 돌려준다.

    사람이 scenario.json 을 직접 열어 고쳤을 때 쓴다. 모르고 다시 렌더하면 그 편집이
    의도대로 들어갔는지 알 수 없다. 도구로 고치는 길은 scenario_patch 이고, 그쪽은 검증까지
    한다 — 이 도구는 **읽기 전용이라 아무것도 반영하지 않는다.**

    돌려주는 것 — 씬별 차이 목록과 사람이 읽는 요약(summary_md). 그 요약은 재심의
    발제문으로 그대로 쓸 수 있다. 실제 반영은 `wda revise --rebuild`, 다시 조립하려면
    scenario_build 다.
    """
    state = get_session()
    mod, err = _lazy_import("wdpipeline.revise")
    if mod is None:
        return error_envelope(state, "PIPELINE_UNAVAILABLE", f"wdpipeline.revise: {err}")
    root = get_settings().data_dir
    try:
        current, built = mod.load_pair(
            root / "pipeline" / run_id / "scenario.json",
            root / "build" / (slug or run_id),
        )
    except FileNotFoundError as exc:
        return error_envelope(
            state, "NOT_FOUND", str(exc),
            "run_id 와 빌드 슬러그가 다르면 slug 를 넘겨라. 빌드 전이면 먼저 빌드하라.",
        )
    diff = mod.diff_scenario(current, built)
    data = dict(diff)
    data["run_id"] = run_id
    data["summary_md"] = mod.change_summary_md(diff, run_id=run_id)
    hint = ("변경이 없다 — 마지막 빌드가 현재 시나리오와 같다."
            if not diff["changed"] else
            "사람 편집이 있다. summary_md 를 발제로 재심의를 열거나, 그대로 반영하려면 "
            "`wda revise --run {0} --rebuild` 를 돌려라.".format(run_id))
    return ok_envelope(state, data, hint)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True,
    idempotentHint=False, openWorldHint=False,
))
@_block_owned
def scenario_patch(
    run_id: _RunId,
    ops: Annotated[list[PatchOp], Field(
        description="적용할 원자 연산 목록. 하나라도 거부되거나 검증에 실패하면 전체가 "
                    "취소되고 원본은 그대로 남는다.", max_length=50)],
) -> dict:
    """핀포인트 패치 — 원자 연산 목록을 정본(patch_scenario)으로 적용·전량 검증·재빌드한다.

    연산: set_data{scene,path,value} / set_narration{scene,text} / set_dur{scene,dur} /
    set_tpl{scene,tpl} / set_stills{scene,stills} / reorder{names} / remove_scene{scene} /
    insert_scene{after,tpl,data,name?,dur?}. 하나라도 거부되거나 검증에 실패하면
    전체 취소된다 (원본 무손상). 성공 시 사람이 읽는 diff 요약을 반환한다.
    """
    state = get_session()
    patch_mod, err = _lazy_import("wdpipeline.patch")
    if patch_mod is None:
        return error_envelope(
            state, "PIPELINE_UNAVAILABLE", f"wdpipeline.patch 를 불러올 수 없다: {err}",
            "wdpipeline 모듈이 아직 구현 중일 수 있다. 구현 완료 후 다시 호출하라.",
        )
    bd, scen, web_run, ctx_err = _scene_ctx(state, run_id)
    if ctx_err:
        return ctx_err
    scenario = json.loads(scen.read_text(encoding="utf-8"))
    # MCP 길은 PatchOp 모델로 검증돼 들어오고, 웹 길(wdweb.deliberation.call_tool)은 이
    # 함수를 직접 불러 dict 를 그대로 넘긴다 — 두 길을 모두 받아 dict 로 맞춘다.
    raw_ops = [o.model_dump(mode="json", exclude_none=True) if hasattr(o, "model_dump") else o
               for o in ops]
    try:
        patched, diffs = patch_mod.patch_scenario(scenario, raw_ops)
    except patch_mod.PatchError as exc:
        return error_envelope(
            state, "PATCH_REJECTED", "; ".join(exc.errors[:8]),
            "전체 취소되었다 (원본 무손상). 거부 사유를 반영해 ops 를 수정 후 재호출하라. "
            "씬 이름·경로는 scene_list 로 확인할 수 있다.",
        )
    scen.write_text(json.dumps(patched, ensure_ascii=False, indent=2), encoding="utf-8")
    entry, berr = _ensure_scene_build(bd, scen)
    if berr:
        return error_envelope(
            state, "BUILD_FAILED",
            f"패치는 저장됐지만 재빌드에 실패했다: {berr}",
            "scenario.json 은 갱신된 상태다. 빌드 오류를 해결한 뒤 다시 호출하라.",
        )
    total = round(sum(float(s["dur"]) for s in patched["scenes"]), 3)
    if web_run is not None:
        webruns, _ = _lazy_import("wdweb.runs")
        if webruns is not None:
            webruns.update_run(
                run_id, build_dir=str(entry.parent), entry=entry.name,
                scenario_summary={
                    "scene_count": len(patched["scenes"]), "total_dur": total,
                    "core_message": patched["meta"]["core_message"],
                },
            )
    data = ScenarioPatchOut(
        run_id=run_id, applied=diffs, scenario_path=str(scen),
        build_dir=str(entry.parent), entry=entry.name,
        scene_count=len(patched["scenes"]), total_dur=total,
    )
    return ok_envelope(
        state, data.model_dump(mode="json"),
        "패치가 적용되고 재빌드까지 끝났다. applied 의 diff 요약을 사용자에게 그대로 전하고, "
        "필요하면 scene_still/scene_html 로 수정 결과를 확인시켜라.",
    )


# ── 엔트리 ───────────────────────────────────────────────────────────


def main() -> None:
    """wdmcp 콘솔 엔트리 — stdio 트랜스포트로 기동한다 (stdout은 프로토콜 전용, 로그는 stderr)."""
    logging.basicConfig(stream=sys.stderr, level=get_settings().log_level)
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    log.info("wdmcp_server_start", transport="stdio")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
