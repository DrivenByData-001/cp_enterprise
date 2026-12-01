# Direct posting-to-CV workflow

Implemented on `codex/simplified-application-workflow`. This is a first usable end-to-end path alongside the existing advanced review tools. It does not migrate or change Profile360 facts and does not automatically submit applications.

```mermaid
flowchart TD
    URL[Posting URL] --> Read[Read public page]
    Read -->|Unreadable| Retry[Notification: paste text or upload PDF]
    Retry --> Text[Posting text or PDF]
    Read --> Dup{Matching posting?}
    Text --> Dup
    Dup -->|No| Save[Save posting]
    Dup -->|Yes| Choice[Update / Replace / Discard new]
    Choice -->|Update| Diff[Compare and merge selected differences]
    Choice -->|Replace| Save
    Choice -->|Discard| Existing[Existing role]
    Diff --> Save
    Save --> Analyse[Compact requirements and likely hiring priorities]
    Analyse -->|Import only| Role[Role in opportunities]
    Analyse -->|Import and draft CV| App[Create or reopen application]
    Existing --> App
    Role --> App
    App --> Stories[Match full career evidence to requirements]
    Stories --> Write[Write employment narratives]
    Write --> Validate[Check citations and employment attribution]
    Validate --> CV[Saved CV draft]
    CV --> Download[Review and download Word or PDF]
    CV --> Refine[Optional editorial request]
    Refine --> Stories
    Analyse -. Optional .-> Terms[Accept all terminology]
    Analyse -. Optional .-> Pathways[Potential outward career pathways]
    App -. Optional .-> Track[Application tracking, notes and outcomes]
```

For a readable, non-duplicate posting with existing career evidence, the user supplies the input and clicks **Import and draft CV**. Extraction, application creation, story matching and writing proceed without checklist approvals. **One-step AI import** saves and analyses the role without creating an application. Existing applications have **Write or refine CV** as their primary continuation; advanced preparation remains available.

## Data and behaviour

- `POST /api/workflow/fetch` reads public HTTP(S) pages with DNS/IP validation on every redirect, bounded response size and network timeouts. It prefers JobPosting structured data. Blocked or unreadable websites return a paste/upload recovery message. There is no browser automation or paywall bypass.
- Capture checks normalised text, canonical URLs (preserving meaningful query IDs), employer/title when supplied, and similar text. A matching posting requires a choice. The final write repeats duplicate detection and checks the existing revision to prevent stale merges.
- Update merges selected textual differences and updates the supplied posting date; an omitted date retains the existing value. Replace replaces the source and derived role fields, clearing an omitted date. Role identity and application history survive both. `role_source_revision` stores the earlier source, role metadata, brief, terms and requirement-review states. Old extracted claims remain as rejected history rather than continuing to count as accepted current requirements. Explicit user assertions are retained.
- Capture commits before AI work. The posting remains recoverable if analysis fails. AI work holds no database transaction open. A changed posting or career record causes an in-flight generation to return a conflict rather than overwrite newer work.
- Successful analysis records its prompt/model and output in the shared extraction-run history, so the corpus processor recognises the captured document as already processed. Role-map embeddings remain a separate optional rebuild through the existing Role map control; they do not delay drafting.
- `role_workflow_brief` holds compact independent dimensions, exact source quotations, explicit/inferred hiring priorities with reasons, and inferred progression/adjacent/broader pathways. The role kernel has no fixed axis count; each new axis includes a plain-English test question. Its expanded comparison table shows axis, scope and test question, with horizontal scrolling on narrow screens. Older saved analyses remain readable; Refresh role analysis adds test questions and reconsiders the previous grouping. Requirement IDs (`D1R1`, etc.) are deterministic within that source revision. Vocabulary observations continue to use the existing shared tables; accept-all reuses the existing proposal-resolution service.
- Generation reads the full career records through the existing Profile360 reader; accepted capability mappings and positioning adoption are not prerequisites. The story plan can associate multiple employment-specific examples with one requirement. Each story must cite substantive evidence from one explicit employment group, and a real requirement from that brief.
- The writer receives the role brief, requirement index, story plan, career evidence and any editorial instructions. It writes complete bullets with context, contribution and supported significance, keeping limits on ownership and approval. The existing attribution validator assigns bullets to employment episodes and supplies reverse chronology. A bounded correction attempt can repair grounding mistakes; empty output is rejected.
- CV drafts use the existing `application_artifact` lifecycle. Old drafts are superseded only after successful generation. New CVs freeze employment metadata so saved/downloaded versions are stable. Downloads contain narrative content, not evidence handles or internal review notes. The optional name/contact header is supplied at download time. Final manual editing is available in Word; in-app refinement currently uses editorial instructions.
- Profile overview renders the narrative instead of raw database fields. The capability list loads component totals in one aggregate query rather than two queries per capability. Coverage explains that zero mapped evidence does not mean no relevant experience.

## Historic applications: existing backend tables

No separate “cold applications” table is needed. `jobber.application` references a `jobber.role_instance`; use an observed posting for the historic role and a `closed` or `withdrawn` application record for a completed attempt. Multiple completed attempts per role are permitted.

Record actual submission/outcome dates in `jobber.application_event.event_at`. Event types include `submitted`, `rejected`, `offer_received`, `offer_accepted`, `offer_declined`, `withdrawn`, `role_closed`, `closed` and `other`; `label`, `notes` and `details` hold further context. `created_at` is record-entry time and is distinct from when the event happened. The regular create-application API intentionally rejects a new application to an expired posting; direct historic loading can populate these tables transactionally. Application status and outcome events are separate fields and should both be populated consistently.

## Validation and rollout

The migration is additive. Install the backend requirements (including `python-docx` and `reportlab`) and run the normal migration/startup procedure before using the new UI. Build the frontend with `npm run build`.

Tests cover duplicate detection, selected merges, revision conflicts, retained history, AI failure recovery, idempotent terminology acceptance, valid source quotations, ungated CV generation, frozen employment metadata and Word/PDF contents. Browser tests cover the direct URL-to-CV journey and mobile overflow. AI results in automated tests are fixtures: these prove workflow and grounding mechanics, not live model writing quality or production latency.

The supplied private CV examples informed the editorial structure (profile, employment bullets, capabilities and qualifications); their contents are not checked into the repository. A live quality comparison against those examples remains a rollout evaluation. No deployment or production data modification is part of this change.

## Import correction: employer and advertised pay

The simplified analysis reads employer identity from the entire source, including benefits and closing paragraphs. It captures stated compensation with verbatim source evidence and automatically writes validated observations to Economics. Automatically captured pay has distinct provenance and no human review timestamp; refreshes preserve existing pay review decisions. Unsupported or unverifiable pay produces an inline warning without blocking the role import. Pension percentages and unspecified bonuses are not numeric salary or bonus observations.

For an already analysed role, use **Understand this role → Refresh role analysis**. This reruns extraction against the saved source without creating a duplicate role and preserves its terminology decisions. Updated/replaced source documents retire pay automatically captured from their old versions. Deploy both frontend and backend from the workflow branch; this correction needs no new migration. Automated regression coverage uses the Aviva €80,000–€109,000 excerpt, monthly salary rejection, pension/bonus separation, pay review preservation and the Economics resolver.

## Follow-on work

- Reusable, user-editable career story packets across applications, with stable wording and source lineage.
- Longitudinal requirement analysis by role family and seniority. Source/brief revisions are now preserved; cohort analysis and visualisations are not implemented here.
- Reconcile capability evidence mappings and measure catalogue latency against the production corpus; the batch-query fix does not itself prove a production latency target.
- Persist preferred CV header/layout settings and support direct in-app prose editing.
- Background job progress/recovery for long AI calls; the initial path uses bounded, sequential synchronous requests. No promise of a fixed number of minutes is made before live timing.
