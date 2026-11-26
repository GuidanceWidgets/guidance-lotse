# Guidance Widgets integration

This package exposes native Lotse strategies through the Guidance Widgets HTTP
contract. It accepts provenance snapshots, returns `GuidanceResult` objects, and
forwards accept, reject, and snooze feedback to the original Lotse actions.
Guidance does not require a semantic state. A legacy `metadata.guidance.state`
field is ignored; candidates are grouped by strategy and topic instead.

## Run the adapter

In a Python 3.9+ virtual environment, install this checkout from the repository root.

```sh
python -m pip install -e . "uvicorn[standard]"
```

Set these environment variables to your YAML directories before starting the adapter. The demo launcher sets both automatically.

```text
LOTSE_STRATEGY_PATH=/path/to/strategy_configs
LOTSE_STATE_PATH=/path/to/state_vector
```

Optional variables:

- `LOTSE_GUIDANCE_TOP_N`: maximum number of suggestions returned; defaults to `3`.
- `LOTSE_ALLOWED_ORIGINS`: comma-separated browser origins.
- `LOTSE_PLAYGROUND_ENABLED=1`: enables the local YAML playground endpoints.

```sh
python -m uvicorn lotse.integrations.guidance_widgets.api:create_app --factory --host 127.0.0.1 --port 8021
```

## Withdrawing live guidance

For a live withdrawal, send `DELETE /sessions/{session_id}/suggestions/{suggestionId}`.
Read `suggestionId` from a candidate. All alternatives from one issuance share it.
The response contains the current guidance and the IDs withdrawn by this operation.
Retries after withdrawal or feedback leave later issuances untouched. The adapter
also checks the strategy's `should_retract` on polls and before accepting live feedback.

## Historical guidance recovery

The adapter keeps only previously presented candidates and their source references
in the engine session's memory. No application-state snapshots or disk cache are
created. New page sessions start with an empty history.

- `POST /sessions/{id}/guidance/recovery`: send `candidateId` and the current
  `basedOnStateRevision`. Returns the original candidate at the current revision.
  Unknown candidates, missing targets, concurrent changes, and expired suggestions
  return 409 with an explanation.
- `POST /sessions/{id}/guidance/recovery/feedback`: send a `FeedbackRequest` after
  the user's historical decision. Repeated event IDs are idempotent. This does not
  replace the normal live-feedback endpoint or relax its revision checks. It
  removes the matching native suggestion (all its alternatives) from live results
  and returns the current `GuidanceResult` so the frontend can update immediately.

An action can implement `can_recover(candidate, ctx, delta)`, returning `True` or
an explanation/`False`. Check the old action against the current context, separately
from automatic timing and cooldown conditions. Without this hook, application is
limited to the original state revision. The frontend must additionally validate
the current widget's options, numeric bounds, and application-specific constraints.

Historical feedback reuses the action's timing-only `reset_after_feedback(ctx)`
hook, when provided, and clears its `suggested` flag. The same reset can be used
by live feedback handlers. It does not replay the mutable live accept/reject/snooze
callbacks or change preference thresholds. When a newer suggestion from the same
action is already active, its mutable state is preserved and the reset is skipped.
Other live suggestions remain available.


