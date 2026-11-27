# wdmcp 툴 11종의 입출력 pydantic 스키마 — PLAN §3 툴 부록의 실체 (봉투 data 페이로드 정본)
from __future__ import annotations

from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

# ── 공통 ──────────────────────────────────────────────────────────────


class ToolModel(BaseModel):
    """모든 툴 스키마의 베이스. 오타 필드를 조기에 잡기 위해 extra 금지."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ErrorInfo(ToolModel):
    """봉투 error 필드 — 항상 구조화해 반환한다 (MCP 예외 전파 금지)."""

    code: str
    message: str
    hint: str = ""


class MeetingLedgerSummary(ToolModel):
    """봉투 session 필드의 회의 1건 원장 요약."""

    run_id: str | None = None
    delivered_personas: list[str] = Field(default_factory=list)
    delivered_cards: int = 0
    delivered_fragments: int = 0
    modules_delivered: bool = False
    known_refs_count: int = 0
    fact_counter: int = 0


class SessionSummary(ToolModel):
    """봉투 session 필드 — stdio 프로세스 수명 동안의 전달 원장 요약."""

    session_id: str
    started_at: str
    meetings: dict[str, MeetingLedgerSummary] = Field(default_factory=dict)


class Envelope(ToolModel):
    """모든 툴이 공유하는 반환 봉투 {ok, data, session, claude_instructions, error}."""

    ok: bool
    data: dict | None
    session: SessionSummary
    claude_instructions: str
    error: ErrorInfo | None


# ── 회의 툴 5종 ───────────────────────────────────────────────────────


class RoundInfo(ToolModel):
    round_no: int
    name: str
    speaker_order: str
    cycles: int
    citation_required: bool


class NextSpeakerInfo(ToolModel):
    role: str
    expert_id: str | None = None
    round_no: int
    round_name: str


class MeetingStartOut(ToolModel):
    """meeting_start 성공 페이로드."""

    status: Literal["created"] = "created"
    meeting_id: str
    type: str
    topic: str
    participants: list[str]
    run_id: str | None = None
    fragments_loaded: int = 0
    rounds: list[RoundInfo]
    next_speaker: NextSpeakerInfo | None


class BriefingRound(ToolModel):
    round_no: int
    name: str
    instruction: str
    citation_required: bool


class BriefingSpeaker(ToolModel):
    role: str
    expert_id: str | None = None
    name_ko: str | None = None


class PersonaDelivery(ToolModel):
    """페르소나 델타 전달 — 회의당 최초 1회만 full, 이후 recall (토큰 최소화)."""

    delivery: Literal["full", "recall", "none"]
    system_prompt: str | None = None
    recall: str | None = None
    note: str | None = None


class BriefingCard(ToolModel):
    """지식카드 전달 1건. card_id가 known_refs에 등재되어 인용 가능해진다."""

    card_id: str
    title: str
    confidence: str
    body_md: str


class BriefingFact(ToolModel):
    """보고서 조각(fragment) 근거 1건. ref(frag_id)가 known_refs에 등재된다."""

    marker: str = Field(description="[F#] 회의 전역 연번 마커")
    ref: str = Field(description="frag_id — citations.ref로 쓸 수 있는 유일 키")
    type: str = ""
    text: str
    source: str = ""
    confidence: float | str | None = None
    widget: str = Field(default="", description="원천 위젯 타입 (flowchart·table·progress_bar…)")
    structured: str = Field(
        default="",
        description="구조 위젯 요약 한 줄 — '표 4열×7행: 단계/담당/기한/상태', "
        "'흐름도 6노드 선형', '진행률 7계열: 100%/100%/70%'. 씬 템플릿 선택 근거다. "
        "빈 문자열이면 구조 없는 텍스트 조각.",
    )


class ModuleIndexEntry(ToolModel):
    """모듈 축약 인덱스 1행 — id·용도 한 줄·props 요약·in_scope (PLAN §6.3 재사용 모드)."""

    id: str
    type: str = "scene-template"
    status: str = "draft"
    version: str = ""
    nat_default: float | None = None
    summary: str = ""
    props: str = ""
    in_scope_hint: str = ""
    # 템플릿 계약 — 자수는 포맷(copy_guide)이 담지만 **개수·낭독 대상은 스키마에만** 있다.
    # 둘 다 실리지 않으면 심의는 직관으로 말하고, 직관이 실측을 이긴다
    # (format_review 2026-10-24: AU 가 "카드 2장 상한" 을 주장했으나 실제는 3장이었다).
    # 포맷에 베껴 적지 않는다 — 베끼면 템플릿이 올라갈 때 어긋난다. 스키마를 가리킨다.
    structure: str = Field(default="", description="배열 필드의 개수 제약 (cards 3~4 꼴)")
    read_fields: str = Field(default="", description="게이트2 낭독 예산이 재는 x-read 필드")


class ModulesDelivery(ToolModel):
    """모듈 축약 인덱스 델타 전달 — 회의당 최초 1회만 full, 이후 ID recall."""

    delivery: Literal["full", "recall"]
    index: list[ModuleIndexEntry] | None = None
    module_ids: list[str] = Field(default_factory=list)
    recall: str | None = None


class TurnGist(ToolModel):
    turn_no: int
    speaker: str
    stance: str | None = None
    gist: str


class SpeakingRules(ToolModel):
    """meeting_submit_turn 필드 작성 규약."""

    round_no: int
    round_name: str
    citation_required: bool
    stance_enum: list[str]
    artifact_types: list[str]
    length_hint: str
    citation_note: str


class BriefingOut(ToolModel):
    """meeting_get_briefing 성공 페이로드."""

    meeting_id: str
    topic: str
    meeting_type: str
    round: BriefingRound
    speaker: BriefingSpeaker
    persona: PersonaDelivery
    cards: list[BriefingCard] = Field(default_factory=list)
    already_delivered_cards: list[str] = Field(default_factory=list)
    facts: list[BriefingFact] = Field(default_factory=list)
    modules: ModulesDelivery
    recent_turns: list[TurnGist] = Field(default_factory=list)
    speaking_rules: SpeakingRules


class CitationIn(ToolModel):
    """meeting_submit_turn citations 원소."""

    ref: str = Field(min_length=1)
    quote: str = ""


class ArtifactIn(ToolModel):
    """meeting_submit_turn artifacts 원소."""

    type: str
    content: str = Field(min_length=1)
    owner_expert_id: str | None = None


class SubmitTurnOut(ToolModel):
    accepted: Literal[True] = True
    turn_no: int
    status: str
    round_no: int
    next_speaker: NextSpeakerInfo | None


class MeetingStatusOut(ToolModel):
    meeting_id: str
    topic: str
    type: str
    status: str
    participants: list[str]
    round_index: int
    total_rounds: int
    current_round: str | None
    turns_total: int
    recent_turns: list[TurnGist]
    next_speaker: NextSpeakerInfo | None
    delivered_personas: list[str]
    known_refs_count: int
    modules_delivered: bool


class MeetingCloseOut(ToolModel):
    meeting_id: str
    status: str
    closed_at: str | None
    turns_total: int
    decisions: int
    action_items: int
    open_issues: int
    minutes_path: str


# ── 파이프라인 툴 4종 ─────────────────────────────────────────────────


class ReportIngestOut(ToolModel):
    """report_ingest 성공 페이로드 — report.norm.json 저장 결과."""

    run_id: str
    doc_id: str | int | None = None
    title: str = ""
    pages: int = 0
    norm_path: str


class FragmentPreview(ToolModel):
    frag_id: str
    type: str = ""
    text: str = ""


class FragmentizeOut(ToolModel):
    """report_fragmentize 성공 페이로드 — fragments.json 저장 결과."""

    run_id: str
    fragments_total: int
    by_type: dict[str, int] = Field(default_factory=dict)
    preview: list[FragmentPreview] = Field(default_factory=list)
    fragments_path: str


class SceneBrief(ToolModel):
    name: str
    dur: float
    tpl: str


class ScenarioBuildOut(ToolModel):
    """scenario_build 성공 페이로드 — 회의 산출물 집계 + ScenarioDoc 조립·검증 결과."""

    meeting_id: str
    run_id: str
    scenario_path: str
    core_message: str
    duration_sec: float
    scene_count: int
    scenes: list[SceneBrief] = Field(default_factory=list)
    validation_errors: list[str] = Field(default_factory=list)
    meeting_decisions: list[str] = Field(default_factory=list)
    scenario_patches: int = 0


# ── 씬 툴 4종 (핀포인트 수정 — PLAN §5.9) ─────────────────────────────


class SceneInfo(ToolModel):
    """씬 1건 요약 — scene_list 페이로드 행."""

    name: str
    tpl: str = ""
    dur: float = 0
    nat: float | None = None
    stills: list[float] = Field(default_factory=list)
    narration: str = ""
    data_ref: str = ""
    data_brief: str = Field(default="", description="씬 data 압축 JSON 요약 (240자 절단)")


class SceneListOut(ToolModel):
    """scene_list 성공 페이로드."""

    run_id: str
    build_dir: str
    count: int
    scenes: list[SceneInfo] = Field(default_factory=list)


class SceneHtmlOut(ToolModel):
    """scene_html 성공 페이로드 — 파일로 저장하고 경로를 반환한다."""

    run_id: str
    scene: str
    mode: Literal["light", "self"]
    still: float | None = None
    html_path: str
    size_bytes: int


class SceneStillOut(ToolModel):
    """scene_still 성공 페이로드 — 스틸 PNG 저장 경로."""

    run_id: str
    scene: str
    t: float | None = None
    png_path: str
    size_bytes: int


class ScenarioPatchOut(ToolModel):
    """scenario_patch 성공 페이로드 — 사람이 읽는 diff 요약과 재빌드 결과."""

    run_id: str
    applied: list[str] = Field(default_factory=list, description="연산별 diff 요약")
    scenario_path: str
    build_dir: str | None = None
    entry: str | None = None
    scene_count: int
    total_dur: float


# ── 렌더 툴 2종 ───────────────────────────────────────────────────────

# 문서 3형식은 같은 잡 큐를 탄다 — 워커가 스레드라 PDF 의 sync Playwright 가 안전하고,
# 폴링(render_status)·열람 URL 배관을 그대로 재사용한다.
RENDER_TARGETS = ("video", "pptx", "html", "pdf", "docx")
DOC_TARGETS = ("html", "pdf", "docx")
DOC_STYLES = ("report", "brief", "memo")
# PPTX 조립 방식 — hybrid 는 글자를 편집할 수 있고 image 는 화면 그대로 그림 한 장이다.
PPTX_MODES = ("hybrid", "image")

JobStatus = Literal["queued", "building", "rendering", "done", "failed"]


class RenderJob(ToolModel):
    """렌더 잡 원장 1건 — data/render_jobs/{job_id}.json의 파이썬 표현 (파일이 진실)."""

    job_id: str
    status: JobStatus = "queued"
    targets: list[str]
    scenario_path: str | None = None
    build_dir: str | None = None
    entry: str | None = None
    fps: int | None = None
    run_dir: str | None = None      # 문서 조립 원천 (data/pipeline/{run_id})
    doc_style: str = "report"
    pptx_mode: str = "hybrid"
    pptx_verify: bool = False       # report | brief | memo
    narration: bool = False         # VoiceRecorder 실측 → 씬 재조정 → 먹싱 (결정 56~59)
    outputs: dict[str, str] = Field(default_factory=dict)
    detail: dict = Field(default_factory=dict)
    error: str | None = None
    created_at: str
    updated_at: str


class RenderSubmitOut(ToolModel):
    job_id: str
    status: JobStatus
    targets: list[str]
    job_path: str


# ── QA 툴 1종 ────────────────────────────────────────────────────────


class QaGateResult(BaseModel):
    """게이트 위반 1건 — wdqa 계약 {gate, rule, scene, severity, detail}. 여분 필드 허용."""

    model_config = ConfigDict(extra="allow")

    gate: str | int | None = None
    rule: str | None = None
    scene: str | None = None
    severity: str | None = None
    detail: str | None = None


class QaRunOut(ToolModel):
    """qa_run 성공 페이로드 — 리포트는 심의 인용 근거(지식카드 후보)가 된다."""

    build_path: str
    gates: list[str] | None = None
    passed: bool
    results: list[QaGateResult] = Field(default_factory=list)


# ── scenario_patch 연산 (MCP 공통 계약 C5) ────────────────────────────────
#
# 종전에는 `ops: list[dict]` 라 스키마가 자유형 객체였다. 모델은 인자 스키마만 보고
# 값을 짓는데, 자유형이면 어떤 열쇠가 있는지 알 수 없어 지어낸다. 연산마다 모델을
# 두고 `op` 를 판별자로 묶어 $defs 에 이름이 드러나게 한다.
#
# 연산 이름의 정본은 wdpipeline.patch.OPS 다 — 어긋나면 기동에서 터진다(_assert_ops_match).


class _SceneOp(BaseModel):
    """씬 하나를 가리키는 연산의 공통 부분."""

    model_config = ConfigDict(extra="forbid")

    scene: str = Field(description="대상 씬 이름. scene_list 가 돌려준 name 을 그대로 쓴다.",
                       min_length=1)


class SetDataOp(_SceneOp):
    """씬 데이터의 한 칸을 바꾼다."""

    op: Literal["set_data"]
    path: str = Field(description="씬 data 안의 점 경로. 예: decision.points 또는 steps.0.what.",
                      min_length=1)
    value: Any = Field(description="새 값. 템플릿 스키마의 꼴·자수 상한을 지켜야 한다.")


class SetNarrationOp(_SceneOp):
    """씬 내레이션 대본을 바꾼다."""

    op: Literal["set_narration"]
    text: str = Field(description="새 내레이션 대본. 길이는 게이트 2 가 씬 길이와 대조한다.")


class SetDurOp(_SceneOp):
    """씬 재생 길이를 바꾼다."""

    op: Literal["set_dur"]
    dur: float = Field(description="재생 길이(초).", gt=0, le=300)


class SetTplOp(_SceneOp):
    """씬 템플릿을 갈아끼운다."""

    op: Literal["set_tpl"]
    tpl: str = Field(description="템플릿 참조. 예: process@1. 고를 수 있는 값은 module_list 가 돌려준다.",
                     min_length=1)


class SetStillsOp(_SceneOp):
    """씬의 대표 스틸 시각을 바꾼다."""

    op: Literal["set_stills"]
    stills: list[float] = Field(description="스틸 시각 목록(초). 씬 길이 안이어야 한다.",
                                min_length=1, max_length=10)


class RemoveSceneOp(_SceneOp):
    """씬을 뺀다."""

    op: Literal["remove_scene"]


class ReorderOp(BaseModel):
    """씬 순서를 바꾼다."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["reorder"]
    names: list[str] = Field(description="새 순서의 씬 이름 전부. 빠진 씬이 있으면 거부된다.",
                             min_length=1)


class InsertSceneOp(BaseModel):
    """씬을 새로 끼운다."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["insert_scene"]
    after: str = Field(description="이 씬 뒤에 끼운다. 맨 앞에 두려면 빈 문자열.")
    tpl: str = Field(description="새 씬의 템플릿 참조. 예: x-next@1.", min_length=1)
    data: dict[str, Any] = Field(description="새 씬의 data. 그 템플릿 스키마를 만족해야 한다.")
    name: str | None = Field(default=None, description="씬 이름. 비우면 서버가 짓는다.")
    dur: float | None = Field(default=None, description="재생 길이(초). 비우면 템플릿 기본값.",
                              gt=0, le=300)


PatchOp = Annotated[
    SetDataOp | SetNarrationOp | SetDurOp | SetTplOp | SetStillsOp
    | RemoveSceneOp | ReorderOp | InsertSceneOp,
    Field(discriminator="op"),
]


def _assert_ops_match() -> None:
    """PatchOp 유니온이 wdpipeline.patch.OPS 와 어긋나면 기동에서 터뜨린다."""
    from wdpipeline.patch import OPS

    declared = {
        get_args(m.model_fields["op"].annotation)[0]
        for m in (SetDataOp, SetNarrationOp, SetDurOp, SetTplOp, SetStillsOp,
                  RemoveSceneOp, ReorderOp, InsertSceneOp)
    }
    if declared != set(OPS):
        raise RuntimeError(
            f"PatchOp 가 patch.OPS 와 어긋난다 — 모델 {sorted(declared)} / 정본 {sorted(OPS)}"
        )
