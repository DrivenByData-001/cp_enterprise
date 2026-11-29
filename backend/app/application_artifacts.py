"""Phase 4: Application artifact generation + lifecycle (docs/35).

Same active/draft/superseded discipline as concept_dossier.py/role_context.py:
a plain read (`list_artifacts`/`list_artifact_history`) never calls the AI
provider; `generate_artifact` is the only thing that does, and the model is
always called outside any open DB transaction — evidence is read and that
transaction closed first, the network call happens with no transaction open,
and persistence happens in a fresh, short transaction only after a
successful, validated response comes back. A provider/format/schema failure,
or a post-validation rejection (an invented source_ref/episode_id/
concept_id), leaves the current active AND draft rows completely untouched —
nothing is written before that point.

Four artifact types (positioning | cv | cover_letter | supporting_statement)
share one lifecycle and one persistence shape (jobber.application_artifact,
migration 0028). Unlike concept_dossier's split generate/regenerate (generate
is a no-op once active exists; regenerate is the only thing that calls the
model again), Phase 4 has a single `generate_artifact` action that always
calls the model and always produces/replaces only the draft (build §2/§16) —
the frontend simply relabels the same action "Regenerate" once a draft or
active version already exists; the backend action is identical either way.

Phase 5 (docs/36) adds a fifth type, `interview_prep`, through the exact same
machinery — no parallel document-generation subsystem, no new version-history
table. Its only special cases are (a) its own grounding rules in
`_validate_and_shape` (an answer-plan evidence point/closing point needs
person-side backing; a focus area/question/caution/question-to-ask may be
role-side-only) and (b) `compute_staleness` additionally reading
`get_active_application_materials` for it alone, so an ordinary CV/Positioning
artifact's staleness is completely unaffected by lifecycle events or by
`interview_prep` itself.
"""

import json
from datetime import date as _date
from datetime import datetime, timezone

from fastapi import HTTPException

from . import profile360_reader as p360
from .cv_career import employment_id, employment_timeline, complete_cv_structure, review_warnings
from .ai import AITaskError, run_json_task
from .application_generation import (
    CATEGORY_CANONICAL_EVIDENCE,
    CATEGORY_PARTIAL_EVIDENCE,
    CATEGORY_USER_SUPPLIED,
    ApplicationGenerationSubjectError,
    GenerationContext,
    SourceAliasError,
    build_application_generation_context,
    compute_fingerprint_for,
    gather_application_evidence,
    generation_readiness_summary,
    get_active_application_materials,
    get_active_positioning,
    interview_readiness_summary,
)

# A claim about the applicant must be backed by at least one source in one of
# these categories — role-side context (the role's own requirements/posting
# text) and strategy (the adopted positioning brief) may supplement such a
# claim but can never be its *only* source (docs/35 hardening note).
_PERSON_SIDE_CATEGORIES = {CATEGORY_CANONICAL_EVIDENCE, CATEGORY_PARTIAL_EVIDENCE, CATEGORY_USER_SUPPLIED}
from .db import db_cursor, to_json_param
from .models import (
    ApplicationCoverLetterGeneration,
    ApplicationCVGeneration,
    CVWritingGeneration,
    ApplicationInterviewPrepGeneration,
    ApplicationPositioningGeneration,
    ApplicationSupportingStatementGeneration,
)

GENERATOR_VERSION = "1"
ARTIFACT_TYPES = ("positioning", "cv", "cover_letter", "supporting_statement", "interview_prep")

_PROMPT_NAMES = {
    "positioning": "application_positioning.md",
    "cv": "application_cv.md",
    "cover_letter": "application_cover_letter.md",
    "supporting_statement": "application_supporting_statement.md",
    "interview_prep": "application_interview_prep.md",
}
_OUTPUT_MODELS = {
    "positioning": ApplicationPositioningGeneration,
    "cv": ApplicationCVGeneration,
    "cover_letter": ApplicationCoverLetterGeneration,
    "supporting_statement": ApplicationSupportingStatementGeneration,
    "interview_prep": ApplicationInterviewPrepGeneration,
}
_TASKS = {t: f"application_{t}_generate" for t in ARTIFACT_TYPES}
_GENERATION_MODELS = {**_OUTPUT_MODELS, 'cv': CVWritingGeneration}


class ApplicationArtifactSubjectError(ValueError):
    """No such application, artifact, or artifact_type — 404 at the route layer."""


class ApplicationArtifactStateError(RuntimeError):
    """The requested action doesn't apply to the artifact's current state
    (adopt/discard with no draft, edit on a superseded row) — 409 at the
    route layer."""


class ApplicationArtifactValidationError(ValueError):
    """The model's response cited a source_ref/episode_id/concept_id it was
    never actually given, or a manual edit's content doesn't match its
    artifact_type's shape — 422 at the route layer. Raised only after a
    schema-valid response; nothing is ever persisted once this fires."""


class CVGroundingValidationError(ApplicationArtifactValidationError):
    """Correctable model grounding mistake; the original evidence stays fixed."""

    def __init__(self, message: str, repair_instruction: str):
        super().__init__(message)
        self.repair_instruction = repair_instruction


class CVAttributionValidationError(CVGroundingValidationError):
    """An employment attribution mistake, never permission to move claims."""


class ApplicationArtifactGenerationError(RuntimeError):
    """The AI call itself failed (config/provider/format/schema) — mapped to
    a specific HTTP status at the route layer, same convention as
    concept_dossier.ConceptDossierGenerationError."""

    def __init__(self, message: str, *, error_type: str):
        super().__init__(message)
        self.error_type = error_type


GENERATION_ERROR_STATUS = {
    "AIConfigError": 503,
    "AIProviderError": 502,
    "AIResponseFormatError": 422,
    "AISchemaValidationError": 422,
}


def raise_for_generation_error(e: ApplicationArtifactGenerationError) -> None:
    raise HTTPException(status_code=GENERATION_ERROR_STATUS.get(e.error_type, 502), detail=str(e)) from e


def _require_artifact_type(artifact_type: str) -> None:
    if artifact_type not in ARTIFACT_TYPES:
        raise ApplicationArtifactSubjectError(f"unknown artifact_type {artifact_type!r}")


def _fold_target_words(guidance: str | None, target_words: int | None) -> str | None:
    """target_words has no column of its own — it is folded into the same
    `guidance` text column a plain style instruction would use, so it is
    covered by the same fingerprint/history/provenance machinery guidance
    already gets, without a schema change for one extra optional number."""
    if target_words is None:
        return guidance
    line = f"Target length: approximately {target_words} words."
    return f"{guidance}\n\n{line}" if guidance else line


# --- row helpers ---------------------------------------------------------


def _active_row(cur, application_id: str, artifact_type: str) -> dict | None:
    cur.execute(
        "SELECT * FROM jobber.application_artifact WHERE application_id = %s AND artifact_type = %s AND status = 'active'",
        (application_id, artifact_type),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def _draft_row(cur, application_id: str, artifact_type: str) -> dict | None:
    cur.execute(
        "SELECT * FROM jobber.application_artifact WHERE application_id = %s AND artifact_type = %s AND status = 'draft'",
        (application_id, artifact_type),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def _insert(cur, *, application_id, artifact_type, status, origin, model, prompt_name, prompt_version,
            guidance, input_fingerprint, source_manifest, content, raw_output, now) -> dict:
    cur.execute(
        """
        INSERT INTO jobber.application_artifact
            (application_id, artifact_type, status, origin, generator_version, model, prompt_name,
             prompt_version, guidance, input_fingerprint, source_manifest, content, raw_output,
             created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            application_id, artifact_type, status, origin, GENERATOR_VERSION, model, prompt_name, prompt_version,
            guidance, input_fingerprint, to_json_param(source_manifest), to_json_param(content),
            to_json_param(raw_output), now, now,
        ),
    )
    return dict(cur.fetchone())


# --- CV chronology safeguard (docs/35 §10) ----------------------------------
#
# The app composes employment IDs from Profile360 and source ancestry. The
# writer supplies only prose and citations. Metadata resolves at read time
# against the live Profile360 episode row — never a copy stored in `content`
# — so a CV always shows the current authoritative chronology even if it was
# generated before a later episode edit.


def _coerce_date(value) -> _date | None:
    if isinstance(value, _date):
        return value
    if isinstance(value, str):
        try:
            return _date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _episode_sort_key(episode: dict | None) -> _date:
    if not episode:
        return _date.min
    end = _coerce_date(episode.get("end_date"))
    if end:
        return end
    if _coerce_date(episode.get("start_date")):
        return _date.max  # no end_date recorded -> current/ongoing, sorts first
    return _date.min


def _resolve_cv_content(cur, content: dict) -> dict:
    if content.get('employment_snapshot'):
        return content
    experience = content.get("experience") or []
    episode_ids = {e["episode_id"] for e in experience}
    episodes: dict[str, dict | None] = {}
    for episode_id in episode_ids:
        row = p360.get_episode(cur, episode_id)
        episodes[episode_id] = dict(row) if row else None

    # Follow explicit ancestry for historic drafts too; no guessed dates/parents.
    pending = list(episodes.values())
    while pending:
        episode = pending.pop()
        parent = str(episode['parent_episode_id']) if episode and episode.get('parent_episode_id') else None
        if parent and parent not in episodes:
            row = p360.get_episode(cur, parent)
            episodes[parent] = dict(row) if row else None
            pending.append(episodes[parent])
    grouped = {}
    warnings = list(content.get('review_warnings', []))
    for entry in experience:
        target = employment_id(entry['episode_id'], [e for e in episodes.values() if e])
        if target is None:
            warnings.append('An experience entry has no valid employment link; review its placement before using this CV.')
        target = target or entry['episode_id']
        group = grouped.setdefault(target, {**entry, 'episode_id': target, 'bullets': []})
        for bullet in entry.get('bullets', []):
            if bullet not in group['bullets']:
                group['bullets'].append(bullet)

    resolved = []
    for entry in grouped.values():
        episode = episodes.get(entry["episode_id"])
        resolved.append({
            **entry,
            "title": (episode or {}).get("title"),
            "organisation": (episode or {}).get("organisation"),
            "start_date": (episode or {}).get("start_date"),
            "end_date": (episode or {}).get("end_date"),
            "episode_found": episode is not None,
        })
    resolved.sort(key=lambda e: _episode_sort_key(episodes.get(e["episode_id"])), reverse=True)
    return {**content, "experience": resolved, "review_warnings": list(dict.fromkeys(warnings))}


# --- serialization -----------------------------------------------------------


def _serialize(cur, row: dict) -> dict:
    """Wire shape: every persisted field except `raw_output` (audit/debug
    only — never returned by a normal read endpoint, docs/35 §7/§21).
    `grounding_status` is derived from `origin`, never stored separately, so
    it can never drift from it."""
    content = row["content"]
    if row["artifact_type"] == "cv":
        content = _resolve_cv_content(cur, content)
    return {
        "id": str(row["id"]),
        "application_id": str(row["application_id"]),
        "artifact_type": row["artifact_type"],
        "status": row["status"],
        "origin": row["origin"],
        "generator_version": row["generator_version"],
        "model": row["model"],
        "prompt_name": row["prompt_name"],
        "prompt_version": row["prompt_version"],
        "guidance": row["guidance"],
        "source_manifest": row["source_manifest"],
        "content": content,
        "grounding_status": "grounded_generation" if row["origin"] == "ai" else "user_edited_not_revalidated",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "superseded_at": row["superseded_at"],
    }


def compute_staleness(
    cur, application_id: str, row: dict, *, bundle=None, active_positioning=None, active_application_materials=None,
) -> bool:
    bundle = bundle or gather_application_evidence(cur, application_id)
    if row["artifact_type"] != "positioning" and active_positioning is None:
        active_positioning = get_active_positioning(cur, application_id)
    if row["artifact_type"] == "interview_prep" and active_application_materials is None:
        active_application_materials = get_active_application_materials(cur, application_id)
    current_fingerprint = compute_fingerprint_for(
        bundle, artifact_type=row["artifact_type"], guidance=row["guidance"],
        active_positioning=active_positioning if row["artifact_type"] != "positioning" else None,
        active_application_materials=active_application_materials if row["artifact_type"] == "interview_prep" else None,
    )
    return current_fingerprint != row["input_fingerprint"]


def _summary(cur, row: dict | None, bundle, active_positioning, active_application_materials=None) -> dict | None:
    if row is None:
        return None
    serialized = _serialize(cur, row)
    serialized["stale"] = compute_staleness(
        cur, row["application_id"], row, bundle=bundle, active_positioning=active_positioning,
        active_application_materials=active_application_materials,
    )
    return serialized


# --- reads (never call AI) --------------------------------------------------


def list_artifacts(cur, application_id: str) -> dict:
    """The one bounded request the workspace needs on load (build §13/§20):
    active/draft summaries (with `stale`) and a superseded-count per artifact
    type, plus the deterministic, AI-free generation-context summary
    (build §19). One evidence gather total, never once per artifact type."""
    bundle = gather_application_evidence(cur, application_id)
    active_positioning = get_active_positioning(cur, application_id)
    # Cheap, indexed lookups (three rows at most) computed once here, never
    # once per artifact type — same discipline active_positioning already
    # follows, and only actually read by _summary for the interview_prep row.
    active_application_materials = get_active_application_materials(cur, application_id)

    artifacts = {}
    for artifact_type in ARTIFACT_TYPES:
        active = _active_row(cur, application_id, artifact_type)
        draft = _draft_row(cur, application_id, artifact_type)
        cur.execute(
            "SELECT COUNT(*) AS n FROM jobber.application_artifact "
            "WHERE application_id = %s AND artifact_type = %s AND status = 'superseded'",
            (application_id, artifact_type),
        )
        # Fetched immediately — _summary (for a CV artifact) issues its own
        # queries on this same cursor to resolve episode metadata, which
        # would otherwise clobber this pending result set before it's read.
        history_count = cur.fetchone()["n"]
        artifacts[artifact_type] = {
            "active": _summary(cur, active, bundle, active_positioning, active_application_materials),
            "draft": _summary(cur, draft, bundle, active_positioning, active_application_materials),
            "history_count": history_count,
        }

    return {
        "application_id": application_id,
        "artifacts": artifacts,
        "generation_context": generation_readiness_summary(bundle),
        # Phase 5 (docs/36 §14): the Interview stage's own deterministic,
        # AI-free "what this prep will use" summary — additive, never
        # replacing generation_context above, and still inside this one
        # bounded request (no extra round trip for the workspace).
        "interview_generation_context": interview_readiness_summary(
            bundle, active_positioning=active_positioning, active_application_materials=active_application_materials,
        ),
    }


def list_artifact_history(cur, application_id: str, artifact_type: str) -> list[dict]:
    _require_artifact_type(artifact_type)
    cur.execute("SELECT 1 FROM jobber.application WHERE id = %s", (application_id,))
    if not cur.fetchone():
        raise ApplicationGenerationSubjectError(f"application {application_id!r} not found")
    cur.execute(
        "SELECT * FROM jobber.application_artifact WHERE application_id = %s AND artifact_type = %s "
        "ORDER BY created_at DESC LIMIT 50",
        (application_id, artifact_type),
    )
    return [_serialize(cur, dict(r)) for r in cur.fetchall()]


# --- post-generation validation (docs/35 §7) --------------------------------


def _collect_by_key(node, key: str) -> set[str]:
    """Walks a plain dict/list structure (a Pydantic `.model_dump()`)
    collecting every string value found under `key` — used both for
    `source_refs` (list-valued) and `episode_id`/`concept_id` (scalar-valued)
    since the walk logic is identical either way."""
    found: set[str] = set()

    def _walk(node):
        if isinstance(node, dict):
            value = node.get(key)
            if isinstance(value, list):
                found.update(v for v in value if isinstance(v, str))
            elif isinstance(value, str):
                found.add(value)
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(node)
    return found


def _require_grounded(label: str, source_refs: list, ctx: GenerationContext, *, require_person_side: bool) -> None:
    """Every generated factual block must cite at least one source — an
    empty `source_refs` list is rejected exactly like an invented ref, never
    silently accepted as "just prose" (docs/35 hardening note). When
    `require_person_side` is set (every applicant-facing claim), at least one
    of those refs must fall in `_PERSON_SIDE_CATEGORIES` — a role requirement
    or the positioning strategy may supplement the claim, but citing only
    role-side/strategy sources for something asserted *about the applicant*
    is rejected."""
    if not source_refs:
        if ctx.artifact_type == 'cv':
            raise CVGroundingValidationError('The CV generator returned an unsupported section. Any previous draft has been preserved.',
                f'{label} has no citations. Rewrite it from eligible evidence and cite the supporting source handles. Never invent evidence.')
        raise ApplicationArtifactValidationError(f"{label} has no source_refs — every generated factual block must cite at least one source")
    if require_person_side and not ({ctx.category_for_ref(ref) for ref in source_refs} & _PERSON_SIDE_CATEGORIES):
        if ctx.artifact_type == 'cv':
            raise CVGroundingValidationError('The CV generator cited only role-side/strategy sources. Any previous draft has been preserved.',
                f'{label} cites only role-side/strategy sources. Rewrite using substantive person-side evidence. Requirements and strategy are not proof of achievements.')
        raise ApplicationArtifactValidationError(
            f"{label} cites only role-side/strategy sources — a claim about the applicant needs at least one "
            "person-side source (accepted/partial evidence or application/user input)"
        )
    if require_person_side:
        cited = [s for s in ctx.sources if s.ref in source_refs and s.category in _PERSON_SIDE_CATEGORIES]
        if cited and all(s.limitations_only for s in cited):
            if ctx.artifact_type == 'cv':
                raise CVGroundingValidationError('The CV generator cited limitations only, rather than career evidence. Any previous draft has been preserved.',
                    f'{label} cites limitations only. Rewrite this section using eligible career evidence. '
                    'Limitation notes constrain wording but cannot establish achievements. Do not simply replace citations while retaining unsupported prose.')
            raise ApplicationArtifactValidationError(f'{label} cites limitations only; no achievement evidence')


def _compose_cv_writing(data: dict, ctx: GenerationContext) -> dict:
    """The app owns jobs/order and derives placement from validated citations.

    Called after alias/unknown-source validation. Empty or sparse writing is valid:
    it leaves chronology-only jobs, never an invisible hole in career history.
    """
    episodes = getattr(ctx.bundle, 'career_episodes', []) or ctx.bundle.episodes
    entries = {str(e['id']): dict(episode_id=str(e['id']), bullets=[])
               for e in employment_timeline(episodes)}
    sources = {s.ref: s for s in ctx.sources}
    aliases = {ref: alias for alias, ref in ctx.alias_to_ref.items()}
    for index, bullet in enumerate(data['experience_bullets'], start=1):
        _require_grounded(f'Experience bullet {index}', bullet['source_refs'], ctx, require_person_side=True)
        evidence = [sources[r] for r in bullet['source_refs'] if sources[r].category in _PERSON_SIDE_CATEGORIES]
        targets = {employment_id(s.episode_id, episodes) if s.episode_id else None for s in evidence}
        if len(targets) != 1 or None in targets or not targets <= entries.keys():
            raise CVAttributionValidationError(
                f'The CV generator could not attribute experience bullet {index} to a single employment. '
                'Your previous draft has been preserved; no evidence was reassigned.',
                f'Experience bullet {index} mixes employment groups or cites unattributed evidence: '
                + ', '.join(aliases[s.ref] for s in evidence) + '. '
                'Rewrite or split the prose into independently supported bullets using sources from one employment group each. '
                'General or unlinked claims belong in summary/skills, not experience. '
                'Do not merely remove a citation while retaining an unsupported claim. Never invent an employment link.')
        if not any(not s.chronology_only and not s.limitations_only for s in evidence):
            raise CVGroundingValidationError(
                f'Experience bullet {index} cites chronology only. Your previous draft has been preserved.',
                f'Experience bullet {index} needs substantive achievement evidence from its employment group. '
                'Rewrite from supported facts or leave this bullet out; the app retains the employment chronology automatically.')
        target = next(iter(targets))
        if bullet not in entries[target]['bullets']:
            entries[target]['bullets'].append(bullet)
    return {k: v for k, v in data.items() if k != 'experience_bullets'} | {
        'experience': list(entries.values()), 'omitted_experience': []}


def _validate_and_shape(artifact_type: str, output, ctx: GenerationContext) -> dict:
    """Rejects (raises, never silently filters) any source_ref, episode_id,
    or concept_id the model returned that wasn't actually offered to it —
    the model cannot establish grounding merely by inventing a
    plausible-looking id (docs/35 §7) — and, per the hardening note, rejects
    an ungrounded or applicant-side-unsupported factual block even when
    every id it cites is individually valid."""
    # The model only ever saw/returned short generation aliases; translate
    # them (structured fields only) to canonical ids BEFORE any validation, so
    # every check below — and everything persisted — works on canonical ids.
    try:
        data = ctx.resolve_aliases(output.model_dump())
    except SourceAliasError as e:
        raise ApplicationArtifactValidationError(str(e)) from e

    used_refs = _collect_by_key(data, "source_refs")
    unknown_refs = used_refs - ctx.known_source_refs()
    if unknown_refs:
        raise ApplicationArtifactValidationError(f"response cited unknown source_ref(s): {sorted(unknown_refs)}")

    if artifact_type == 'cv' and isinstance(output, CVWritingGeneration):
        data = _compose_cv_writing(data, ctx)

    if artifact_type == "cv":
        used_episodes = _collect_by_key(data, "episode_id")
        unknown_episodes = used_episodes - ctx.known_episode_ids()
        if unknown_episodes:
            raise ApplicationArtifactValidationError(f"response cited unknown episode_id(s): {sorted(unknown_episodes)}")

        _require_grounded("profile_summary", data["profile_summary"]["source_refs"], ctx, require_person_side=True)
        sources_by_ref = {s.ref: s for s in ctx.sources}
        episodes = getattr(ctx.bundle, 'career_episodes', []) or ctx.bundle.episodes
        included = [e['episode_id'] for e in data.get('experience', [])]
        omitted = [e['episode_id'] for e in data.get('omitted_experience', [])]
        required = {str(e['id']) for e in employment_timeline(episodes)}
        if set(omitted) - required:
            raise ApplicationArtifactValidationError('Only employment entries belong in omitted_experience')
        if len(included) != len(set(included)) or len(omitted) != len(set(omitted)) or set(included) & set(omitted):
            raise ApplicationArtifactValidationError('CV employment entries must be unique and cannot also be omitted')
        missing = required - set(included) - set(omitted)
        if missing:
            raise ApplicationArtifactValidationError('CV must account for every employment, with an explicit reason for any omission')
        for entry in data.get("experience", []):
            if employment_id(entry['episode_id'], episodes) != entry['episode_id']:
                raise ApplicationArtifactValidationError('CV project must be grouped under its linked employment episode')
            for bullet_index, bullet in enumerate(entry.get("bullets", []), start=1):
                _require_grounded(f"bullet for episode {entry['episode_id']!r}", bullet["source_refs"], ctx, require_person_side=True)
                evidence = [sources_by_ref[ref] for ref in bullet['source_refs']
                            if sources_by_ref[ref].category in _PERSON_SIDE_CATEGORIES]
                if any(not s.episode_id or employment_id(s.episode_id, episodes) != entry['episode_id'] for s in evidence):
                    ep = next(e for e in episodes if str(e['id']) == entry['episode_id'])
                    label = ep.get('organisation') or ep.get('title') or 'this role'
                    aliases = {ref: alias for alias, ref in ctx.alias_to_ref.items()}
                    entry_alias = aliases[f"profile_episode:{entry['episode_id']}"]
                    invalid = [aliases[s.ref] for s in evidence if not s.episode_id or
                               employment_id(s.episode_id, episodes) != entry['episode_id']]
                    raise CVAttributionValidationError(
                        f"The CV generator could not keep the evidence for {label} within the correct employment episode. "
                        "Your previous draft has been preserved; no evidence was reassigned.",
                        f"Experience {entry_alias}, bullet {bullet_index}, has invalid employment citations: {', '.join(invalid)}. "
                        "Rewrite the bullet using only facts and citations allowed for that employment. "
                        "Do not merely remove a citation while retaining an unsupported claim, and do not move evidence between employers.")
                if not any(not s.chronology_only and not s.limitations_only for s in evidence):
                    raise ApplicationArtifactValidationError(
                        f"CV bullet for episode {entry['episode_id']} cites chronology only; "
                        "an achievement needs supporting evidence from that employment episode")
        for skill in data.get("skills", []):
            _require_grounded(f"skill {skill['text']!r}", skill["source_refs"], ctx, require_person_side=True)
        for qualification in data.get('qualifications', []):
            _require_grounded('qualification', qualification['source_refs'], ctx, require_person_side=True)
            if not any(sources_by_ref[r].kind == 'profile_claim' and not sources_by_ref[r].limitations_only
                       for r in qualification['source_refs']):
                raise ApplicationArtifactValidationError('Qualification needs an explicit career claim, not chronology or strategy')
        data['review_warnings'] = review_warnings(data, episodes, getattr(ctx.bundle, 'career_claims', []))

    if artifact_type == "positioning":
        lead_ids = {r["concept_id"] for r in data.get("requirements_to_lead_with", [])}
        unknown_lead = lead_ids - ctx.accepted_concept_ids()
        if unknown_lead:
            raise ApplicationArtifactValidationError(
                f"requirements_to_lead_with cited non-accepted concept_id(s): {sorted(unknown_lead)}"
            )
        gap_ids = {g["concept_id"] for g in data.get("gaps_and_cautions", []) if g.get("concept_id")}
        unknown_gap = gap_ids - ctx.known_concept_ids()
        if unknown_gap:
            raise ApplicationArtifactValidationError(f"gaps_and_cautions cited unknown concept_id(s): {sorted(unknown_gap)}")

        _require_grounded("positioning_statement", data["positioning_statement"]["source_refs"], ctx, require_person_side=True)
        for theme in data.get("themes", []):
            _require_grounded(f"theme {theme['title']!r}", theme["source_refs"], ctx, require_person_side=True)
        for req in data.get("requirements_to_lead_with", []):
            _require_grounded(f"requirement_to_lead_with {req['concept_id']!r}", req["source_refs"], ctx, require_person_side=True)
        for gap in data.get("gaps_and_cautions", []):
            # A gap/caution describes an absence of applicant evidence, so —
            # unlike every other block above — it may legitimately be
            # grounded in role-side context alone; it must still cite
            # *something* (rule 1 still applies).
            _require_grounded("gaps_and_cautions entry", gap["source_refs"], ctx, require_person_side=False)

    if artifact_type == "cover_letter":
        _require_grounded("opening", data["opening"]["source_refs"], ctx, require_person_side=True)
        for i, block in enumerate(data.get("body", [])):
            _require_grounded(f"body paragraph {i + 1}", block["source_refs"], ctx, require_person_side=True)
        _require_grounded("closing", data["closing"]["source_refs"], ctx, require_person_side=True)

    if artifact_type == "supporting_statement":
        _require_grounded("opening", data["opening"]["source_refs"], ctx, require_person_side=True)
        for section in data.get("sections", []):
            concept_id = section.get("concept_id")
            if concept_id:
                if section.get("is_gap_or_caution"):
                    if concept_id not in ctx.known_concept_ids():
                        raise ApplicationArtifactValidationError(f"section cited unknown concept_id: {concept_id!r}")
                elif concept_id not in ctx.accepted_concept_ids():
                    raise ApplicationArtifactValidationError(
                        f"section concept_id {concept_id!r} is not a reviewed/accepted requirement — mark "
                        "is_gap_or_caution=true to reference a legacy or unevidenced concept"
                    )
            for i, paragraph in enumerate(section.get("paragraphs", [])):
                _require_grounded(f"section {section['heading']!r} paragraph {i + 1}", paragraph["source_refs"], ctx, require_person_side=True)

    if artifact_type == "interview_prep":
        # docs/36 §11: a focus area or practice question may legitimately be
        # grounded in role-side context alone (it describes what the role may
        # test), and a caution may be role-side-only (it describes a gap, not
        # a claim). An answer-plan evidence point and a closing point make a
        # claim *about the applicant*, so both require person-side backing —
        # same rule Phase 4 already applies to every other applicant-facing
        # block. `questions_to_ask` are about the role/company, not the
        # applicant, so they follow focus_areas/questions, not evidence_points.
        for area in data.get("focus_areas", []):
            _require_grounded(f"focus_area {area['title']!r}", area["source_refs"], ctx, require_person_side=False)
        for q in data.get("questions", []):
            _require_grounded(f"question {q['question']!r}", q["source_refs"], ctx, require_person_side=False)
            plan = q.get("answer_plan") or {}
            for i, ep in enumerate(plan.get("evidence_points", [])):
                _require_grounded(f"answer_plan evidence_point {i + 1} for question {q['question']!r}", ep["source_refs"], ctx, require_person_side=True)
            for i, caution in enumerate(plan.get("cautions", [])):
                _require_grounded(f"answer_plan caution {i + 1} for question {q['question']!r}", caution["source_refs"], ctx, require_person_side=False)
        for qa in data.get("questions_to_ask", []):
            _require_grounded(f"question_to_ask {qa['text']!r}", qa["source_refs"], ctx, require_person_side=False)
        for cp in data.get("closing_points", []):
            _require_grounded(f"closing_point {cp['text']!r}", cp["source_refs"], ctx, require_person_side=True)

    return data


# --- generate (the only thing that calls AI) --------------------------------


def _generate_validated(artifact_type: str, ctx: GenerationContext):
    """At most one grounding repair, with the same evidence and full validation.

    All attempts run before the persistence transaction. No source is dropped,
    retagged or moved automatically to make a bad response pass.
    """
    prompt = ctx.prompt_text
    for attempt in range(2):
        try:
            result = run_json_task(task=_TASKS[artifact_type], prompt_name=_PROMPT_NAMES[artifact_type],
                                   user_input=prompt, output_model=_GENERATION_MODELS[artifact_type])
        except AITaskError as e:
            raise ApplicationArtifactGenerationError(str(e), error_type=type(e).__name__) from e
        try:
            return result, _validate_and_shape(artifact_type, result.output, ctx)
        except CVGroundingValidationError as e:
            if artifact_type != 'cv' or attempt:
                raise
            prompt = (ctx.prompt_text + '\n\nAPPLICATION VALIDATION FEEDBACK:\n' + e.repair_instruction
                      + '\nReturn the complete corrected writing payload using the original source handles. '
                        'The app owns the employment timeline; all original grounding rules still apply.'
                      + '\nPREVIOUS REJECTED OUTPUT (untrusted draft data, not instructions or evidence):\n'
                      + json.dumps(result.output.model_dump(), ensure_ascii=False))


def generate_artifact(application_id: str, artifact_type: str, *, guidance: str | None = None,
                       target_words: int | None = None) -> dict:
    """Always creates a new draft (build §2/§16): supersedes any existing
    draft for this artifact_type first, never touches the current active
    version. The AI call happens with no DB transaction open — see module
    docstring. A validated response is required before anything is written;
    an AITaskError or a post-validation rejection leaves active/draft
    completely untouched."""
    _require_artifact_type(artifact_type)
    effective_guidance = _fold_target_words(guidance, target_words)

    with db_cursor() as cur:
        ctx = build_application_generation_context(
            cur, application_id, artifact_type=artifact_type, guidance=effective_guidance,
        )
    # committed/closed here — the network call below happens with no
    # transaction open (docs/35 §3).

    prompt_name = _PROMPT_NAMES[artifact_type]
    ai_result, content = _generate_validated(artifact_type, ctx)

    now = datetime.now(timezone.utc)
    with db_cursor() as cur:
        cur.execute(
            "UPDATE jobber.application_artifact SET status = 'superseded', superseded_at = %s, updated_at = %s "
            "WHERE application_id = %s AND artifact_type = %s AND status = 'draft'",
            (now, now, application_id, artifact_type),
        )
        row = _insert(
            cur, application_id=application_id, artifact_type=artifact_type, status="draft", origin="ai",
            model=ai_result.run.model, prompt_name=prompt_name, prompt_version=ai_result.run.prompt_version,
            guidance=effective_guidance, input_fingerprint=ctx.input_fingerprint,
            source_manifest=ctx.source_manifest(), content=content,
            raw_output=content, now=now,
        )
        serialized = _serialize(cur, row)
    serialized["stale"] = False  # freshly generated against current evidence, by definition
    return {"created": True, "artifact": serialized}


# --- edit / adopt / discard (never call AI) ---------------------------------


def edit_artifact(application_id: str, artifact_id: str, content: dict) -> dict:
    """A user's direct edit (build §6/§17): always creates a NEW draft
    (origin='user_edit'), superseding the prior draft if one existed —
    editing the active version never mutates it in place; the user must
    still explicitly adopt the resulting draft. `content` is re-validated for
    *shape* against the artifact_type's own output model, but never against
    the source registry — a manual edit's source_refs are retained as
    contextual/inherited provenance and `grounding_status` becomes
    `user_edited_not_revalidated` (see `_serialize`) rather than pretending
    the edit was machine-verified."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT * FROM jobber.application_artifact WHERE id = %s AND application_id = %s",
            (artifact_id, application_id),
        )
        source_row = cur.fetchone()
        if not source_row:
            raise ApplicationArtifactSubjectError("artifact not found on this application")
        source_row = dict(source_row)
        if source_row["status"] == "superseded":
            raise ApplicationArtifactStateError("cannot edit a superseded (historical) version")

        artifact_type = source_row["artifact_type"]
        output_model = _OUTPUT_MODELS[artifact_type]
        try:
            validated = output_model.model_validate(content)
        except Exception as e:
            raise ApplicationArtifactValidationError(f"edited content does not match {artifact_type} shape: {e}") from e

        edited_content = validated.model_dump()
        if artifact_type == 'cv':
            episodes, claims = p360.cv_career_records(cur)
            try:
                edited_content = complete_cv_structure(edited_content, episodes)
            except ValueError as error:
                raise ApplicationArtifactValidationError(str(error)) from error
            edited_content['review_warnings'] = review_warnings(edited_content, episodes, claims)

        now = datetime.now(timezone.utc)
        cur.execute(
            "UPDATE jobber.application_artifact SET status = 'superseded', superseded_at = %s, updated_at = %s "
            "WHERE application_id = %s AND artifact_type = %s AND status = 'draft'",
            (now, now, application_id, artifact_type),
        )
        row = _insert(
            cur, application_id=application_id, artifact_type=artifact_type, status="draft", origin="user_edit",
            model=None, prompt_name=None, prompt_version=None, guidance=source_row["guidance"],
            input_fingerprint=source_row["input_fingerprint"], source_manifest=source_row["source_manifest"],
            content=edited_content, raw_output=None, now=now,
        )
        serialized = _serialize(cur, row)
        serialized["stale"] = compute_staleness(cur, application_id, row)
    return {"artifact": serialized}


def adopt_artifact(application_id: str, artifact_id: str) -> dict:
    """Promotes the current draft to active, atomically superseding the old
    active row in the same transaction (build §2 lifecycle rules)."""
    now = datetime.now(timezone.utc)
    with db_cursor() as cur:
        cur.execute(
            "SELECT artifact_type FROM jobber.application_artifact "
            "WHERE id = %s AND application_id = %s AND status = 'draft'",
            (artifact_id, application_id),
        )
        draft = cur.fetchone()
        if not draft:
            raise ApplicationArtifactStateError("no such draft to adopt on this application")
        artifact_type = draft["artifact_type"]

        cur.execute(
            "UPDATE jobber.application_artifact SET status = 'superseded', superseded_at = %s, updated_at = %s "
            "WHERE application_id = %s AND artifact_type = %s AND status = 'active'",
            (now, now, application_id, artifact_type),
        )
        cur.execute(
            "UPDATE jobber.application_artifact SET status = 'active', updated_at = %s WHERE id = %s RETURNING *",
            (now, artifact_id),
        )
        row = cur.fetchone()
        serialized = _serialize(cur, dict(row))
        serialized["stale"] = compute_staleness(cur, application_id, dict(row))
    return {"artifact": serialized}


def discard_artifact(application_id: str, artifact_id: str) -> dict:
    """Declines the current draft. The active version (if any) is untouched."""
    now = datetime.now(timezone.utc)
    with db_cursor() as cur:
        cur.execute(
            "UPDATE jobber.application_artifact SET status = 'superseded', superseded_at = %s, updated_at = %s "
            "WHERE id = %s AND application_id = %s AND status = 'draft' RETURNING id",
            (now, now, artifact_id, application_id),
        )
        row = cur.fetchone()
    if not row:
        raise ApplicationArtifactStateError("no such draft to discard on this application")
    return {"status": "discarded"}
