## ADDED Requirements

### Requirement: Native integration preserves existing ownership
The system SHALL extend the existing Basic Memory main MCP bridge and listener, preserve unsupported request contracts and share the existing model budget.
#### Scenario: Existing model calls consume the quota
- **WHEN** the hourly budget is exhausted by listener classifications
- **THEN** reflection is rejected before a model invocation and evidence-only retrieval remains available

### Requirement: Scoped hooks and recoverable historical ingestion
The system SHALL use the current question and workspace for native history injection and SHALL process explicitly selected history through the existing idempotent queue.
#### Scenario: Same chat changes project
- **WHEN** a later prompt selects another workspace
- **THEN** the hook returns that workspace's applicable history and excludes the previous project's private facts
#### Scenario: Explicit replay of old history
- **WHEN** a historical log is explicitly imported twice after initial baselining
- **THEN** it creates one queued business event without resetting the live cursor

### Requirement: Protected two-phase checkpoint retention
The system SHALL retain current, received, pinned, active, dependent and uncertain checkpoints and SHALL use explicit task/snapshot and plan identities for isolated recovery and cleanup.
#### Scenario: Registration changes after planning
- **WHEN** a checkpoint becomes in-use after a plan is generated
- **THEN** the old plan is rejected and no checkpoint is moved or deleted

### Requirement: Grounded multilingual retrieval
The system SHALL return relevant Chinese or mixed-language notes, support literal Boolean queries, deduplicate source identifiers, preserve citation and scope, and reject empty or invalid input. Current answers SHALL omit superseded policies unless history is explicitly requested.
#### Scenario: Chinese rephrasing
- WHEN a Chinese question rephrases a stored transaction retry policy
- THEN the policy is retrieved with its source and no unrelated repository facts leak.

### Requirement: Evidence-grounded evolving knowledge
The system SHALL retain exact source quotations, bind events to payloads, record contradiction history and refresh knowledge pages after added or deleted evidence.
#### Scenario: Delayed old decision
- WHEN an older decision arrives after a newer correction
- THEN the newer correction remains current and both source records remain inspectable.

### Requirement: Semantic version handoff
The system SHALL bind receiver coverage and writer ownership to explicit task/version identity without using checksum manifests for acceptance.
#### Scenario: Ownership transfer
- WHEN source ownership transfers to a receiver for a snapshot
- THEN the receiver can write only for that snapshot and the source claim is invalidated.

### Requirement: Deployment acquires existing writer ownership
The system SHALL acquire and hold the existing listener lock before replacing installed files or database state and throughout deployment or restore; disabling scheduling alone SHALL NOT establish writer exit.
#### Scenario: Disabled scheduler with an active writer
- **WHEN** the scheduler reports Disabled while the previous writer still holds the lock
- **THEN** installation waits for ownership and preserves that lock until mutation is finished

### Requirement: SQLite restore handles active WAL
The system SHALL restore SQLite state with SQLite's backup API.
#### Scenario: A live connection holds a newer budget
- **WHEN** a backed-up budget of 2 is restored after an active WAL connection changes it to 7
- **THEN** the live connection reads the restored budget of 2

### Requirement: Failed jobs are explicitly recoverable
The system SHALL require explicit event selection and a reason, preserve previous errors and all quota records, and reject unknown selections atomically.
#### Scenario: Explicit recovery is repeated
- **WHEN** a failed job is selected twice for recovery
- **THEN** it is queued once and its failure audit and model quota remain intact

### Requirement: Historical reports distinguish business outcomes
The system SHALL distinguish added events from queued and filtered events.
#### Scenario: An import contains a preference and courtesy
- **WHEN** the import adds one queued preference and one filtered courtesy
- **THEN** it reports two added events, one queued and one filtered; replay adds none

### Requirement: Incremental scoped knowledge
The system SHALL retain source-bound facts and multiple semantic memberships during incremental changes. Only currently eligible evidence in the requesting scope may support automatic context.
#### Scenario: Two accounts of one decision
- **WHEN** two documents express an equivalent decision with the same scope and conditions
- **THEN** the decision occupies one slot with recoverable evidence from both documents
#### Scenario: A correction or withdrawal changes eligibility
- **WHEN** a source changes scope, version, review or content
- **THEN** earlier evidence cannot silently survive as current and unrelated memberships need no fresh inference

### Requirement: Intent and stage aware delivery
The system SHALL prioritize applicable constraints and relevant experience within a bounded response, and distinguish retrieval, completed delivery, adoption and observed outcomes.
#### Scenario: Previously used projects
- **WHEN** a user requests new references for a project with approved prior experience
- **THEN** previous adoptions are returned with evidence ahead of unrelated coding preferences and hidden sources never grant access
#### Scenario: Repeated delivery and an unrelated prompt
- **WHEN** a second request would repeat the same delivered fact in the same task generation or the topic is unrelated
- **THEN** the redundant context is omitted and no positive feedback is inferred

#### Scenario: Browse a fragmented collection
- **WHEN** the local owner explores the collection or a specific workspace
- **THEN** navigation counts distinct documents, distinguishes semantic topics, isolated sources and historical snapshots, and keeps the fine-grained retrieval index scoped
#### Scenario: Explain and recover missing evidence
- **WHEN** an owner inspects a workspace with historical material and independently verified technical decisions
- **THEN** the view explains project and inherited coverage separately, and only reviewed, current, source-bound claims can enter automatic delivery
#### Scenario: An article contains several subjects but only one has been verified
- **WHEN** the owner narrows or withdraws the approved excerpts without changing the original
- **THEN** document navigation preserves its original membership and observation offsets while session delivery uses only the remaining applicable evidence
#### Scenario: A scoped paraphrase has a unique reviewed match
- **WHEN** independent, non-overlapping terms identify one current reviewed source for an adaptive request
- **THEN** it can be selected without inference, the terms grant no extra evidence, and explicit literal constraints still apply
#### Scenario: Withdraw a batch while retaining later decisions
- **WHEN** a recorded batch of scoped technical reviews is withdrawn again or after another review
- **THEN** the system restores only the reference decisions whose matching approvals are still current, retaining subsequent decisions, original articles and review history
#### Scenario: A fresh conversation uses the same workspace as an older task
- **WHEN** the workspace enables file history for fresh sessions and limits task delivery to explicitly associated native sessions
- **THEN** a new conversation can receive relevant personal knowledge and matching file history without inheriting the old task on prompt or compaction, while a bound session still recovers its exact task once per compaction
#### Scenario: Windows native shell and Chinese content
- **WHEN** the user submits a Chinese question through the installed Windows shell under a legacy pipe encoding
- **THEN** the handler uses UTF-8 JSON and the scoped knowledge citation reaches the native request. Equivalent drive paths retain scope and sibling worktrees remain isolated. File history alone grants no task ranking signal.
#### Scenario: Session events arrive before transcript indexing
- **WHEN** a native main session reports startup or compaction before its transcript is indexed
- **THEN** each delivered fact is suppressed within its matching window after a completed flush, until the relevant source or review changes. Another client, session, workspace or transcript cannot suppress or reset that delivery. Compaction permits fresh evidence. Without reliable window or transcript evidence, the client may retry.
#### Scenario: File decompression and conversation compaction share terms
- **WHEN** a question is about unpacking a file
- **THEN** ambiguous compression and file terms alone cannot bring in conversation history. A relevant error identifier, file name or archive-specific source remains eligible.
#### Scenario: Native client trials have client-assigned session IDs
- **WHEN** the operator identifies completed evaluation receipts without user feedback
- **THEN** general usage reports exclude only those receipts, session details remain readable, and trial deliveries cannot earn feedback. A batch containing a receipt with actual feedback leaves all labels unchanged.

### Requirement: Evidence across the daily knowledge lifecycle
The existing listener SHALL distinguish user-owned declarations from client-generated tasks, retain unknown charges, and apply only source-bound, scope-appropriate knowledge.
#### Scenario: Frozen batch encounters a model refusal or capacity limit
- **WHEN** a provider explicitly refuses inference or the shared allowance cannot fit the prepared request
- **THEN** the owner may use a configured alternative only for a confirmed uncharged model refusal under a fresh operation, or wait for the applicable capacity window. Unknown dispatches require reconciliation.
#### Scenario: Scope and action projection
- **WHEN** repository and document evidence suggest a workspace
- **THEN** the owner sees the basis and conflicting identities. Only an admitted projection can be delivered. Every stage retains applicable restrictions and evidence links.
#### Scenario: Verification after a change
- **WHEN** a test runner follows a relevant request in the same task and session window
- **THEN** its previously admitted verification criteria are available once, without assuming continuity across unrelated prompts or workspaces.
#### Scenario: Owner corrects an adopted claim
- **WHEN** a completed turn supplies unambiguous evidence for a current delivered claim
- **THEN** the listener records use at most once. Independent evidence is required for success or failure. Explicit withdrawal holds that review for the workspace. Silence and evaluation runs do not earn votes.

### Requirement: Evolving knowledge navigation
The catalog SHALL adapt local thresholds, expose domain, topic, subtopic and fact drilldowns, and recompute membership after changes without promoting historical sources.
#### Scenario: A topic diverges and later converges
- **WHEN** current evidence separates a group and new revisions restore coherence
- **THEN** navigation shows the split and merge with live source offsets and excludes removed material.
#### Scenario: Feedback changes an association
- **WHEN** a user adopts, corrects or repeatedly declines a delivered source
- **THEN** the affected workspace adjusts eligible associations without counting a delivery as adoption or overriding literal lookup.
#### Scenario: Transfer a validated method
- **WHEN** distinct projects independently verify a compatible method
- **THEN** the local owner can inspect the shared method and evidence. Only explicitly authorized local evidence is available to workspace consumers and withdrawal invalidates reuse.
