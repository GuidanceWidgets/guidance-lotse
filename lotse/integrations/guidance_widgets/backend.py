"""GuidanceWidgets transport adapter for native Lotse engines."""

import os
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Any, Callable, Dict, Optional, Union

import yaml

from .contracts import (
    FeedbackRequest,
    GuidanceCandidate,
    GuidanceResult,
    RecoveryRequest,
    SessionState,
    StateSnapshot,
)
from .mapper import (
    apply_context,
    build_context,
    build_delta,
    build_result,
    build_result_from_candidates,
    suggestion_to_candidates,
)


class FeedbackConflict(ValueError):
    pass


class PlaygroundSessionExpired(ValueError):
    pass


class PlaygroundConfigError(ValueError):
    def __init__(
        self,
        message: str,
        file_path: Optional[str] = None,
        line: Optional[int] = None,
        column: Optional[int] = None,
    ):
        super().__init__(message)
        self.file_path = file_path
        self.line = line
        self.column = column

    def detail(self):
        return {
            "message": str(self),
            "file": self.file_path,
            "line": self.line,
            "column": self.column,
        }


@dataclass
class PresentedGuidance:
    suggestion: Any
    candidate: GuidanceCandidate
    had_widget_inputs: bool


@dataclass
class GuidanceSession:
    engine: Any
    state: Optional[SessionState] = None
    context: Optional[Dict[str, Any]] = None
    presented: Dict[str, PresentedGuidance] = field(default_factory=dict)
    history: Dict[str, PresentedGuidance] = field(default_factory=dict)
    feedback_events: Dict[str, FeedbackRequest] = field(default_factory=dict)
    withdrawn_actions: set = field(default_factory=set)
    lock: RLock = field(default_factory=RLock)


class GuidanceWidgetBackend:
    """Expose native Lotse recommendation state through widget contracts.

    Each session owns one Lotse engine. State updates only replace the Lotse
    context; the widget client's two-second guidance poll drives Lotse's
    action evaluation, matching the native demo's guidance loop. Feedback
    state remains inside the YAML-backed action instances.
    """

    def __init__(
        self,
        strategy_path: Union[str, Path],
        state_path: Union[str, Path],
        engine_factory: Optional[Callable[[], Any]] = None,
        top_n: int = 3,
    ):
        if top_n < 1:
            raise ValueError("top_n must be positive")
        self.strategy_path = Path(strategy_path)
        self.state_path = Path(state_path)
        self.top_n = top_n
        self._engine_factory = engine_factory or self._create_engine
        self._sessions: Dict[str, GuidanceSession] = {}
        self._sessions_lock = RLock()
        self._playground_sessions = []

    @classmethod
    def from_environment(cls):
        strategy_path = os.getenv("LOTSE_STRATEGY_PATH")
        state_path = os.getenv("LOTSE_STATE_PATH")
        if not strategy_path or not state_path:
            raise RuntimeError(
                "LOTSE_STRATEGY_PATH and LOTSE_STATE_PATH are required"
            )
        return cls(
            strategy_path=strategy_path,
            state_path=state_path,
            top_n=int(os.getenv("LOTSE_GUIDANCE_TOP_N", "3")),
        )

    def replace_state(
        self,
        session_id: str,
        snapshot: StateSnapshot,
    ) -> SessionState:
        session = self._session(session_id)
        with session.lock:
            revision = session.state.revision + 1 if session.state else 1
            observed_at = datetime.now(timezone.utc).isoformat()
            state = SessionState(
                session_id=session_id,
                revision=revision,
                observedAt=observed_at,
                widgets=sorted(
                    snapshot.widgets,
                    key=lambda widget: widget.widget_id,
                ),
                interactionSequence=snapshot.interaction_sequence,
                applicationContext=snapshot.application_context,
            )
            context = build_context(snapshot, revision, observed_at)
            previous = session.state
            if previous and (
                previous.widgets != state.widgets
                or previous.interaction_sequence != state.interaction_sequence
                or previous.application_context != state.application_context
            ):
                session.withdrawn_actions.clear()

            session.engine.last_delta = build_delta(session.context, context)
            apply_context(session.engine, context)
            session.state = state
            session.context = context
            # A candidate must be presented again for the new transport
            # revision, while the underlying Lotse suggestion stays active.
            session.presented.clear()
            return state

    def get_guidance(
        self,
        session_id: str,
        requested_level: Optional[Union[int, str]] = None,
    ) -> GuidanceResult:
        session = self._session(session_id)
        with session.lock:
            if session.state is None:
                return build_result([], 0, requested_level, self.top_n)
            retracted = session.engine.suggestions_to_retract()
            self._retract(session.engine, retracted)
            if session.withdrawn_actions:
                session.engine.generate_suggestions(session.withdrawn_actions)
            else:
                session.engine.generate_suggestions()
            return self._current_result(session, requested_level, retracted)

    def revoke(self, session_id: str, suggestion_id: str, requested_level=None) -> GuidanceResult:
        session = self._session(session_id)
        with session.lock:
            matching = [item for item in session.engine.suggestions if item.suggestion.id == suggestion_id]
            self._retract(session.engine, matching)
            # A poll on unchanged inputs must not immediately reissue the action just withdrawn.
            session.withdrawn_actions.update(item.action for item in matching)
            return self._current_result(session, requested_level, matching)

    def submit_feedback(
        self,
        session_id: str,
        feedback: FeedbackRequest,
    ) -> GuidanceResult:
        session = self._session(session_id)
        with session.lock:
            existing = session.feedback_events.get(feedback.event_id)
            if existing is not None:
                if existing != feedback:
                    raise FeedbackConflict(
                        'Feedback event "{}" already exists'.format(
                            feedback.event_id
                        )
                    )
                return self._current_result(
                    session,
                    feedback.requested_level,
                )

            if session.state is None:
                raise FeedbackConflict("The session has no state")
            if feedback.based_on_state_revision != session.state.revision:
                raise FeedbackConflict(
                    "Feedback is based on a stale state revision"
                )

            presented = session.presented.get(feedback.candidate_id)
            if presented is None:
                raise FeedbackConflict(
                    "Feedback candidate is not in the current guidance result"
                )
            suggestion = presented.suggestion
            if suggestion.action.should_retract(session.engine.current_state, session.engine.last_delta, suggestion):
                self._retract(session.engine, [suggestion])
                self._current_result(session, feedback.requested_level)
                raise FeedbackConflict("This suggestion has expired or is no longer applicable")

            callback = getattr(
                suggestion.action,
                feedback.response,
                None,
            )
            if callable(callback):
                callback(
                    suggestion,
                    session.engine.current_state,
                    session.engine.last_delta,
                )
            else:
                raise FeedbackConflict(
                    'Action does not implement "{}"'.format(
                        feedback.response
                    )
                )

            session.feedback_events[feedback.event_id] = feedback
            session.engine.suggestions = [
                item
                for item in session.engine.suggestions
                if item.suggestion.id != suggestion.suggestion.id
            ]
            return self._current_result(session, feedback.requested_level)

    def prepare_recovery(self, session_id: str, payload: RecoveryRequest) -> GuidanceResult:
        session = self._session(session_id)
        with session.lock:
            if session.state is None or payload.based_on_state_revision != session.state.revision:
                raise FeedbackConflict("The widget changed. Please try again.")
            saved = session.history.get(payload.candidate_id)
            if saved is None:
                raise FeedbackConflict("This guidance is no longer available in this session.")
            candidate = saved.candidate
            widgets = session.context.get("widgets", {})
            validator = getattr(saved.suggestion.action, "can_recover", None)
            # App-only strategies can validate recovery using their original evidence.
            # A target observed through widget history must still be present.
            if saved.had_widget_inputs or not callable(validator):
                if any(action.target_widget_id not in widgets for action in candidate.actions):
                    raise FeedbackConflict("The original widget is no longer available.")
            if callable(validator):
                data = candidate.model_dump(by_alias=True) if hasattr(candidate, "model_dump") else candidate.dict(by_alias=True)
                valid = validator(data, session.engine.current_state, session.engine.last_delta)
                if valid is not True:
                    raise FeedbackConflict(valid if isinstance(valid, str) else "This guidance is no longer applicable.")
            elif candidate.based_on_state_revision != session.state.revision:
                raise FeedbackConflict("This guidance does not support recovery after the widget changes.")
            copy_candidate = getattr(candidate, "model_copy", candidate.copy)
            fresh = copy_candidate(update={"based_on_state_revision": session.state.revision})
            return build_result_from_candidates([fresh], session.state.revision, candidate.level or 2, self.top_n)

    def submit_recovery_feedback(self, session_id: str, feedback: FeedbackRequest) -> GuidanceResult:
        """Confirm an explicit historical decision after the frontend applies it.

        Old accept/reject callbacks are not replayed: their mutable thresholds
        describe the live recommendation loop. Reuse a source's timing-only
        reset_after_feedback(ctx) hook without changing preference thresholds.
        """
        session = self._session(session_id)
        with session.lock:
            key = "recovery:" + feedback.event_id
            existing = session.feedback_events.get(key)
            if existing is not None:
                if existing != feedback:
                    raise FeedbackConflict("Recovery feedback event already exists.")
                return self._current_result(session, feedback.requested_level)
            saved = session.history.get(feedback.candidate_id)
            if saved is None:
                raise FeedbackConflict("This guidance is no longer available in this session.")
            original_id = saved.suggestion.suggestion.id
            # An older decision must not reset a newer live suggestion's action.
            newer_active = any(
                item.action is saved.suggestion.action and item.suggestion.id != original_id
                for item in session.engine.suggestions
            )
            if not newer_active:
                reset = getattr(saved.suggestion.action, "reset_after_feedback", None)
                if callable(reset):
                    reset(session.engine.current_state)
                saved.suggestion.action.suggested = False
            session.engine.suggestions = [
                item for item in session.engine.suggestions
                if item.suggestion.id != original_id
            ]
            session.feedback_events[key] = feedback
            return self._current_result(session, feedback.requested_level)

    def get_playground_preset(self, widget_id: str):
        for strategy_file in sorted(self.strategy_path.glob("*.yaml")):
            if strategy_file.name == "meta.yaml":
                continue
            strategy_text = strategy_file.read_text(encoding="utf-8")
            strategy = self._parse_yaml(strategy_file.name, strategy_text)
            guidance = self._guidance_metadata(strategy, strategy_file.name)
            if guidance.get("widget") != widget_id:
                continue

            action_path = self._action_path(strategy, strategy_file.name)
            action_file = self.strategy_path.joinpath(*PurePosixPath(action_path).parts)
            if not action_file.is_file():
                raise PlaygroundConfigError(
                    "Referenced action file does not exist",
                    action_path,
                )
            return {
                "widgetId": widget_id,
                "entrypoint": strategy_file.name,
                "documents": {
                    strategy_file.name: strategy_text,
                    action_path: action_file.read_text(encoding="utf-8"),
                },
            }

        raise PlaygroundConfigError(
            'No strategy is configured for widget "{}"'.format(widget_id)
        )

    def create_playground_session(
        self,
        widget_id: str,
        entrypoint: str,
        documents: Dict[str, str],
    ) -> str:
        normalized_entrypoint = self._document_path(entrypoint)
        if (
            len(PurePosixPath(normalized_entrypoint).parts) != 1
            or not normalized_entrypoint.endswith(".yaml")
            or normalized_entrypoint == "meta.yaml"
        ):
            raise PlaygroundConfigError(
                "The strategy entrypoint must be a top-level .yaml file other than meta.yaml",
                entrypoint,
            )
        if not documents or len(documents) > 8:
            raise PlaygroundConfigError("A run must contain 1 to 8 YAML files")
        if sum(len(value) for value in documents.values()) > 200_000:
            raise PlaygroundConfigError("The YAML configuration is too large")

        normalized = {}
        parsed = {}
        for file_path, content in documents.items():
            path = self._document_path(file_path)
            if path in normalized:
                raise PlaygroundConfigError("Duplicate YAML file", path)
            normalized[path] = content
            parsed[path] = self._parse_yaml(path, content)

        if normalized_entrypoint not in normalized:
            raise PlaygroundConfigError(
                "The strategy entrypoint is missing",
                normalized_entrypoint,
            )
        strategy = parsed[normalized_entrypoint]
        guidance = self._guidance_metadata(strategy, normalized_entrypoint)
        if guidance.get("widget") != widget_id:
            raise PlaygroundConfigError(
                'metadata.guidance.widget must be "{}"'.format(widget_id),
                normalized_entrypoint,
            )
        if type(guidance.get("level")) is not int or guidance["level"] not in {0, 1, 2, 3}:
            raise PlaygroundConfigError(
                "metadata.guidance.level must be 0, 1, 2, or 3",
                normalized_entrypoint,
            )

        action_path = self._action_path(strategy, normalized_entrypoint)
        if len(PurePosixPath(action_path).parts) < 2:
            raise PlaygroundConfigError(
                "Keep the action in a subfolder such as actions/ so Lotse loads only one strategy",
                normalized_entrypoint,
            )
        if action_path not in normalized:
            raise PlaygroundConfigError(
                "The referenced action YAML is missing from this run",
                action_path,
            )
        extra_files = set(normalized) - {normalized_entrypoint, action_path}
        if extra_files:
            raise PlaygroundConfigError(
                "This playground currently supports one strategy and one action",
                sorted(extra_files)[0],
            )

        for file_path, content in normalized.items():
            self._validate_python(file_path, content, parsed[file_path])

        try:
            with tempfile.TemporaryDirectory(prefix="lotse-playground-") as folder:
                root = Path(folder)
                for file_path, content in normalized.items():
                    destination = root.joinpath(*PurePosixPath(file_path).parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(content, encoding="utf-8")
                engine = self._create_engine_from_paths(root, self.state_path)
        except PlaygroundConfigError:
            raise
        except Exception as error:
            raise PlaygroundConfigError(
                "Lotse could not load this configuration: {}".format(error),
                normalized_entrypoint,
            ) from error

        session_id = "playground-{}".format(uuid.uuid4())
        with self._sessions_lock:
            self._sessions[session_id] = GuidanceSession(engine=engine)
            self._playground_sessions.append(session_id)
            while len(self._playground_sessions) > 50:
                expired = self._playground_sessions.pop(0)
                self._sessions.pop(expired, None)
        return session_id

    def _session(self, session_id: str) -> GuidanceSession:
        with self._sessions_lock:
            session = self._sessions.get(session_id)
            if session is None:
                if session_id.startswith("playground-"):
                    raise PlaygroundSessionExpired("This Live Editor session expired. Click Run again.")
                session = GuidanceSession(engine=self._engine_factory())
                self._sessions[session_id] = session
            return session

    def _create_engine(self):
        return self._create_engine_from_paths(
            self.strategy_path,
            self.state_path,
        )

    @staticmethod
    def _create_engine_from_paths(strategy_path: Path, state_path: Path):
        import lotse
        from lotse import action

        # gsrickled 1.0 still imports Lotse's former package name.
        sys.modules.setdefault("guidance_strategies", lotse)
        sys.modules.setdefault("guidance_strategies.action", action)

        from lotse.app.guidance_engine.lotse_engine import LotseEngine

        engine = LotseEngine(
            str(strategy_path),
            str(state_path),
            "meta.yaml",
        )
        # GuidanceAPI.setup_engine() starts with every loaded strategy active
        # and materializes its YAML actions once. Do the same here; later
        # guidance requests only run Lotse's native action evaluation.
        engine.applicable_strategies = engine.strategies
        engine.generate_conditional_actions()
        return engine

    @staticmethod
    def _parse_yaml(file_path: str, content: str):
        try:
            value = yaml.safe_load(content)
        except yaml.MarkedYAMLError as error:
            mark = getattr(error, "problem_mark", None)
            raise PlaygroundConfigError(
                getattr(error, "problem", None) or "Invalid YAML",
                file_path,
                mark.line + 1 if mark else None,
                mark.column + 1 if mark else None,
            ) from error
        if not isinstance(value, dict):
            raise PlaygroundConfigError(
                "The YAML document must contain an object",
                file_path,
            )
        return value

    @staticmethod
    def _document_path(value: str) -> str:
        path = PurePosixPath(value.replace("\\", "/"))
        if (
            not value
            or ":" in value
            or "\0" in value
            or path.is_absolute()
            or ".." in path.parts
            or path.suffix not in {".yaml", ".yml"}
        ):
            raise PlaygroundConfigError("Invalid YAML file path", value)
        return path.as_posix()

    @classmethod
    def _action_path(cls, strategy: Dict[str, Any], strategy_file: str) -> str:
        action = strategy.get("action")
        if not isinstance(action, dict):
            raise PlaygroundConfigError("action must contain file_path", strategy_file)
        file_path = action.get("file_path")
        if not isinstance(file_path, str):
            raise PlaygroundConfigError(
                "action.file_path is required",
                strategy_file,
            )
        return cls._document_path(file_path)

    @staticmethod
    def _guidance_metadata(strategy, file_path):
        metadata = strategy.get("metadata")
        guidance = metadata.get("guidance") if isinstance(metadata, dict) else None
        if not isinstance(guidance, dict):
            raise PlaygroundConfigError("metadata.guidance must be an object", file_path)
        return guidance

    @staticmethod
    def _validate_python(file_path, content, parsed):
        """Locate syntax errors in the top-level Lotse callback bodies."""
        nodes = dict((key.value, value) for key, value in yaml.compose(content).value)
        for name, function in parsed.items():
            if not isinstance(function, dict) or not (
                function.get("type") == "function" or "args" in function
            ):
                continue
            body = function.get("load")
            if not isinstance(body, str):
                continue  # Let Lotse validate the remaining native grammar.
            function_node = nodes.get(str(name))
            if function_node is None:
                continue
            load_node = next(
                value for key, value in function_node.value if key.value == "load"
            )
            arguments = function.get("args")
            parameters = ["self"] + (
                [str(arg) for arg in arguments]
                if isinstance(arguments, (list, dict)) else []
            )
            try:
                # Rickle compiles a method with two extra spaces of indentation.
                source = "def callback({}):\n  {}".format(
                    ",".join(parameters), body.replace("\n", "\n  "),
                )
                compile(source, file_path, "exec")
            except SyntaxError as error:
                is_block = load_node.style in {"|", ">"}
                line = load_node.start_mark.line + (error.lineno if is_block else 1)
                raise PlaygroundConfigError(
                    "{}: {}".format(name, error.msg), file_path, line,
                ) from error

    @staticmethod
    def _retract(engine, retracted) -> None:
        retracted_ids = {item.suggestion.id for item in retracted}
        for suggestion in retracted:
            suggestion.action.retract(
                engine.current_state,
                engine.last_delta,
                suggestion,
            )
        if retracted_ids:
            engine.suggestions = [
                item
                for item in engine.suggestions
                if item.suggestion.id not in retracted_ids
            ]

    def _current_result(
        self,
        session: GuidanceSession,
        requested_level: Optional[Union[int, str]],
        retracted=(),
    ) -> GuidanceResult:
        revision = session.state.revision if session.state else 0
        available = {}
        for suggestion in session.engine.suggestions:
            for candidate in suggestion_to_candidates(suggestion, revision):
                presented = PresentedGuidance(
                    suggestion=suggestion,
                    candidate=candidate,
                    had_widget_inputs=bool(session.state.widgets),
                )
                available[candidate.candidate_id] = presented

        result = build_result_from_candidates(
            (item.candidate for item in available.values()),
            revision,
            requested_level,
            self.top_n,
        )
        result.withdrawn_suggestion_ids = [item.suggestion.id for item in retracted]
        selected_ids = {
            candidate.candidate_id
            for guidance_set in result.sets
            for candidate in guidance_set.candidates
        }
        session.presented = {
            candidate_id: presented
            for candidate_id, presented in available.items()
            if candidate_id in selected_ids
        }
        for candidate_id, presented in session.presented.items():
            session.history.setdefault(candidate_id, presented)
        return result
