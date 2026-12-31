"""Driver for WorkBuddy Desktop's renderer-side ``window.wb`` Host SDK over loopback CDP."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from .cdp_client import LoopbackCdpSession
from .errors import CdpConnectionError, QuotaExhaustedError, SdkExecutionError
from .workbuddy_host import (
    DEFAULT_CDP_HOST,
    DEFAULT_CDP_PORT,
    discover_workbuddy_install,
    ensure_workbuddy_cdp_ready,
    list_running_workbuddy_pids,
    probe_cdp_version,
)

_QUOTA_MARKERS = (
    "积分已用完",
    "额度已用尽",
    "购买积分",
    "升级套餐",
    "insufficient credits",
    "quota exceeded",
    "quota exhausted",
    "rate limit exceeded",
)
_QUOTA_ERROR_EXTRA_MARKERS = (
    "quota",
    "429",
)


@dataclass(frozen=True)
class TurnRequest:
    prompt: str
    client_request_id: str
    model: Optional[str] = None
    mode: Optional[str] = None
    permission_mode: Optional[str] = None
    thought_level: Optional[str] = None
    space_id: Optional[str] = None
    connectors: Optional[Sequence[str]] = None
    expert_id: Optional[str] = None
    conversation_id: Optional[str] = None
    keep_conversation: bool = False
    timeout_sec: float = 300.0


@dataclass(frozen=True)
class TurnOutput:
    text: str
    state: str
    conversation_id: str
    request_id: str
    client_request_id: str
    requested_model: Optional[str]
    observed_model: Optional[str]
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    deleted: bool = False
    elapsed_ms: int = 0
    raw_meta: Dict[str, Any] = field(default_factory=dict)


_ANSWER_BLOCK_TYPES = frozenset({"", "text", "output_text", "markdown"})
_REASONING_BLOCK_TYPES = frozenset(
    {
        "reasoning",
        "thinking",
        "thought",
        "think",
        "reasoning_text",
        "reasoning_content",
        "thought_process",
        "analysis",
    }
)
_INLINE_THOUGHT_RE = re.compile(
    r"<(?P<tag>think|thought|reasoning)\b[^>]*>(?P<body>[\s\S]*?)</(?P=tag)>",
    re.IGNORECASE,
)
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def _looks_like_quota_error(text: str, *, strict_error_field: bool = False) -> bool:
    clean = (text or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if strict_error_field:
        return any(m.lower() in low for m in (*_QUOTA_MARKERS, *_QUOTA_ERROR_EXTRA_MARKERS))
    # Guard against false positives when a normal long assistant answer mentions "quota" or "429".
    if len(clean) > 400:
        return False
    return any(m.lower() in low for m in _QUOTA_MARKERS)


def _strip_inline_thought_tags(text: str) -> tuple[str, List[str]]:
    """Strip inline ``<think>`` / ``<thought>`` / ``<reasoning>`` blocks outside fenced code blocks."""
    if not text or "<" not in text:
        return text.strip(), []

    reasoning: List[str] = []
    segments: List[tuple[bool, str]] = []
    buf: List[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in text.splitlines(keepends=True):
        m = _FENCE_LINE_RE.match(line)
        if m:
            marker = m.group(1)
            if not in_fence:
                if buf:
                    segments.append((False, "".join(buf)))
                    buf = []
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                buf.append(line)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line[m.end() :].strip() == "":
                buf.append(line)
                segments.append((True, "".join(buf)))
                buf = []
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue
        buf.append(line)
    if buf:
        segments.append((in_fence, "".join(buf)))

    out_parts: List[str] = []
    for is_code, seg in segments:
        if is_code:
            out_parts.append(seg)
            continue

        def _collect(match: re.Match[str]) -> str:
            body = match.group("body").strip()
            if body:
                reasoning.append(body)
            return ""

        out_parts.append(_INLINE_THOUGHT_RE.sub(_collect, seg))

    cleaned = "".join(out_parts)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, reasoning


def _is_reasoning_block(item: Dict[str, Any]) -> bool:
    if (
        item.get("isThought")
        or item.get("is_thought")
        or item.get("isThinking")
        or item.get("is_thinking")
        or item.get("thought") is True
    ):
        return True
    item_type = str(item.get("type") or "").strip().lower()
    if item_type in _REASONING_BLOCK_TYPES:
        return True
    for meta_key in ("channel", "category", "role"):
        meta_val = str(item.get(meta_key) or "").strip().lower()
        if meta_val in _REASONING_BLOCK_TYPES:
            return True
    return False


def _extract_text_from_content(content: Any) -> tuple[str, str]:
    """Return ``(answer_text, reasoning_text)`` keeping strictly answer blocks in ``answer_text``."""
    if isinstance(content, str):
        clean, inline_thoughts = _strip_inline_thought_tags(content)
        return clean, "\n\n".join(inline_thoughts).strip()
    if not isinstance(content, list):
        return "", ""
    answer_parts: List[str] = []
    reasoning_parts: List[str] = []
    for item in content:
        if isinstance(item, str):
            clean, inline_thoughts = _strip_inline_thought_tags(item)
            if clean:
                answer_parts.append(clean)
            reasoning_parts.extend(inline_thoughts)
        elif isinstance(item, dict):
            if _is_reasoning_block(item):
                rtxt = item.get("text") or item.get("content") or item.get("reasoning")
                if isinstance(rtxt, str) and rtxt.strip():
                    reasoning_parts.append(rtxt.strip())
                continue
            item_type = str(item.get("type") or "").strip().lower()
            if item_type not in _ANSWER_BLOCK_TYPES:
                # Ignore tool/status/step/artifact/non-answer blocks so they never leak into answer text.
                continue
            txt = item.get("text") if isinstance(item.get("text"), str) else item.get("content")
            if not isinstance(txt, str) or not txt.strip():
                continue
            clean, inline_thoughts = _strip_inline_thought_tags(txt)
            if clean:
                answer_parts.append(clean)
            reasoning_parts.extend(inline_thoughts)
    return "\n\n".join(answer_parts).strip(), "\n\n".join(reasoning_parts).strip()


class WorkBuddySdkDriver:
    """Thread-safe loopback CDP + window.wb SDK driver."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_CDP_HOST,
        port: int = DEFAULT_CDP_PORT,
        auto_launch: bool = True,
        auto_restart: bool = False,
        session_factory: Optional[Callable[[], LoopbackCdpSession]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.auto_launch = bool(auto_launch)
        self.auto_restart = bool(auto_restart)
        self._session_factory = session_factory

    def _open_session(self, *, ensure_ready: bool = True, connect_timeout_sec: float = 5.0) -> LoopbackCdpSession:
        if self._session_factory is not None:
            return self._session_factory()
        if ensure_ready:
            ensure_workbuddy_cdp_ready(
                host=self.host,
                port=self.port,
                auto_launch=self.auto_launch,
                allow_restart=self.auto_restart,
            )
        return LoopbackCdpSession.connect_workbuddy(
            host=self.host,
            port=self.port,
            connect_timeout_sec=connect_timeout_sec,
        )

    def _wait_wb_ready(self, session: LoopbackCdpSession, *, timeout_sec: float = 20.0) -> None:
        deadline = time.monotonic() + float(timeout_sec)
        while time.monotonic() < deadline:
            ready = session.evaluate(
                "Boolean(window.__workbuddyAppReady && window.wb && window.wb.conversations && window.wb.models)",
                await_promise=False,
                timeout_sec=5.0,
            )
            if ready:
                return
            time.sleep(0.35)
        raise CdpConnectionError(
            "wb_sdk_not_ready",
            f"WorkBuddy renderer connected on {self.host}:{self.port}, but window.wb SDK did not become ready within {timeout_sec}s.",
            retryable=True,
        )

    def probe_health(self) -> Dict[str, Any]:
        """Read-only health probe (never launches or restarts WorkBuddy)."""
        install = discover_workbuddy_install()
        pids = list_running_workbuddy_pids()
        cdp_ver = probe_cdp_version(self.host, self.port, timeout_sec=1.2)
        report: Dict[str, Any] = {
            "installed": install is not None,
            "install_version": install.version if install else None,
            "app_exe": str(install.app_exe) if install else None,
            "running_pids": pids,
            "cdp_host": self.host,
            "cdp_port": self.port,
            "cdp_reachable": cdp_ver is not None,
            "browser": cdp_ver.get("Browser") if cdp_ver else None,
            "wb_ready": False,
            "strict_ready": False,
            "models_count": None,
            "spaces_count": None,
            "account_logged_in": None,
            "action_required": None,
        }
        if not cdp_ver:
            if pids:
                report["action_required"] = (
                    f"WorkBuddy Desktop is running without CDP enabled. Run `workbuddy-desktop ensure-cdp --port {self.port} --restart`."
                )
            else:
                report["action_required"] = (
                    f"WorkBuddy Desktop is not running. Run `workbuddy-desktop ensure-cdp --port {self.port}` (or auto_launch will start it minimized)."
                )
            return report

        try:
            with self._open_session(ensure_ready=False, connect_timeout_sec=3.0) as session:
                snap = session.evaluate(
                    """(async () => {
                        const wb = window.wb;
                        const appReady = Boolean(window.__workbuddyAppReady && wb && wb.conversations && wb.models);
                        if (!appReady) return { appReady: false };
                        const ml = await wb.models.list();
                        const models = Array.isArray(ml) ? ml : (ml?.items || []);
                        const sp = wb.spaces && typeof wb.spaces.list === 'function' ? await wb.spaces.list() : [];
                        const spaces = Array.isArray(sp) ? sp : (sp?.items || []);
                        const loggedUid = Boolean(window.sessionStorage && window.sessionStorage.getItem('agents_user_auth_action_logged_in_uid'));
                        return {
                            appReady: true,
                            wbVersion: wb.version || null,
                            appVersion: wb.platform?.appVersion || null,
                            modelsCount: models.length,
                            spacesCount: spaces.length,
                            loggedIn: loggedUid,
                        };
                    })()""",
                    await_promise=True,
                    timeout_sec=10.0,
                )
                if isinstance(snap, dict) and snap.get("appReady"):
                    report["wb_ready"] = True
                    report["wb_version"] = snap.get("wbVersion")
                    report["app_version"] = snap.get("appVersion")
                    report["models_count"] = snap.get("modelsCount")
                    report["spaces_count"] = snap.get("spacesCount")
                    report["account_logged_in"] = snap.get("loggedIn")
                    report["strict_ready"] = True
                else:
                    report["action_required"] = "WorkBuddy renderer is still initializing; retry health check shortly."
        except Exception as exc:
            report["probe_error"] = str(exc)
            report["action_required"] = f"CDP probe failed: {exc}"
        return report

    def list_models(self, *, ensure_ready: bool = True) -> List[Dict[str, Any]]:
        with self._open_session(ensure_ready=ensure_ready) as session:
            self._wait_wb_ready(session)
            raw = session.evaluate(
                """(async () => {
                    const ml = await window.wb.models.list();
                    const items = Array.isArray(ml) ? ml : (ml?.items || []);
                    return items.map(m => ({
                        id: m.id || m.modelId || null,
                        name: m.name || m.displayName || m.id || null,
                        vendor: m.vendor || m.provider || null,
                        credits: m.credits ?? null,
                        is_custom: Boolean((m.id || '').startsWith('custom-local:') || m.vendor === 'Custom' || m.isCustom),
                        is_free: m.credits === 'x0.00' || m.credits === 'x0.00 credits',
                    }));
                })()""",
                await_promise=True,
                timeout_sec=15.0,
            )
            return raw if isinstance(raw, list) else []

    def list_spaces(self, *, ensure_ready: bool = True) -> List[Dict[str, Any]]:
        with self._open_session(ensure_ready=ensure_ready) as session:
            self._wait_wb_ready(session)
            raw = session.evaluate(
                """(async () => {
                    if (!window.wb.spaces || typeof window.wb.spaces.list !== 'function') return [];
                    const sp = await window.wb.spaces.list();
                    const items = Array.isArray(sp) ? sp : (sp?.items || []);
                    return items.map(s => ({
                        id: s.id || null,
                        name: s.name || null,
                        path: s.path || s.workspacePath || null,
                    }));
                })()""",
                await_promise=True,
                timeout_sec=10.0,
            )
            return raw if isinstance(raw, list) else []

    def cancel_conversation(self, conversation_id: str) -> bool:
        if not conversation_id:
            return False
        try:
            with self._open_session(ensure_ready=False, connect_timeout_sec=3.0) as session:
                arg = json.dumps(conversation_id)
                return bool(
                    session.evaluate(
                        f"""(async () => {{
                            const h = await window.wb.conversations.get({arg});
                            if (!h) return false;
                            if (typeof h.cancelByUser === 'function') {{ await h.cancelByUser(); return true; }}
                            if (typeof h.cancel === 'function') {{ await h.cancel(); return true; }}
                            return false;
                        }})()""",
                        await_promise=True,
                        timeout_sec=8.0,
                    )
                )
        except Exception:
            return False

    def delete_conversation(self, conversation_id: str, *, skip_if_active: bool = True) -> bool:
        if not conversation_id:
            return False
        try:
            with self._open_session(ensure_ready=False, connect_timeout_sec=3.0) as session:
                return self._safe_delete_in_session(session, conversation_id, skip_if_active=skip_if_active)
        except Exception:
            return False

    def run_turn(
        self,
        req: TurnRequest,
        *,
        on_conversation_created: Optional[Callable[[str], None]] = None,
    ) -> TurnOutput:
        """Execute a full prompt turn via WorkBuddy's window.wb.conversations SDK."""
        t0 = time.monotonic()
        with self._open_session(ensure_ready=True) as session:
            self._wait_wb_ready(session)

            # Phase 1: create or attach conversation, apply configuration
            setup_payload = json.dumps(
                {
                    "conversationId": req.conversation_id,
                    "spaceId": req.space_id,
                    "model": req.model,
                    "mode": req.mode,
                    "permissionMode": req.permission_mode,
                    "thoughtLevel": req.thought_level,
                    "connectors": list(req.connectors) if req.connectors is not None else None,
                    "expertId": req.expert_id,
                },
                ensure_ascii=False,
            )
            setup = session.evaluate(
                f"""(async () => {{
                    const cfg = {setup_payload};
                    const wb = window.wb;
                    let conv = null;
                    let createdNew = false;
                    if (cfg.conversationId) {{
                        conv = await wb.conversations.get(cfg.conversationId);
                    }} else {{
                        const createOpts = {{}};
                        if (cfg.spaceId) createOpts.spaceId = cfg.spaceId;
                        conv = await wb.conversations.create(createOpts);
                        createdNew = true;
                    }}
                    const cid = conv?.info?.id || cfg.conversationId || null;
                    if (!conv || !cid) {{
                        return {{ ok: false, error: 'conversation_create_failed' }};
                    }}
                    const cm = conv.configManager;
                    const configErrors = [];
                    if (cm) {{
                        if (cfg.model && typeof cm.setModel === 'function') {{
                            const r = await cm.setModel(cfg.model);
                            if (r && typeof r === 'object' && 'errorCode' in r) {{
                                configErrors.push({{ field: 'model', result: r }});
                            }}
                        }}
                        if (cfg.mode && typeof cm.setMode === 'function') {{
                            const r = await cm.setMode(cfg.mode);
                            if (r && typeof r === 'object' && 'errorCode' in r) {{
                                configErrors.push({{ field: 'mode', result: r }});
                            }}
                        }}
                        if (cfg.permissionMode && typeof cm.setPermissionMode === 'function') {{
                            const r = await cm.setPermissionMode(cfg.permissionMode);
                            if (r && typeof r === 'object' && 'errorCode' in r) {{
                                configErrors.push({{ field: 'permissionMode', result: r }});
                            }}
                        }}
                        if (cfg.thoughtLevel && typeof cm.setThoughtLevel === 'function') {{
                            const r = await cm.setThoughtLevel(cfg.thoughtLevel);
                            if (r && typeof r === 'object' && 'errorCode' in r) {{
                                configErrors.push({{ field: 'thoughtLevel', result: r }});
                            }}
                        }}
                        if (Array.isArray(cfg.connectors) && typeof cm.setConnectors === 'function') {{
                            const r = await cm.setConnectors(cfg.connectors);
                            if (r && typeof r === 'object' && 'errorCode' in r) {{
                                configErrors.push({{ field: 'connectors', result: r }});
                            }}
                        }}
                        if (cfg.expertId && typeof cm.setExpertId === 'function') {{
                            const r = await cm.setExpertId(cfg.expertId);
                            if (r && typeof r === 'object' && 'errorCode' in r) {{
                                configErrors.push({{ field: 'expertId', result: r }});
                            }}
                        }}
                    }}
                    return {{
                        ok: true,
                        cid,
                        createdNew,
                        activeModel: cm ? (cm.model || null) : null,
                        activeMode: cm ? (cm.mode || null) : null,
                        activePermission: cm ? (cm.permissionMode || null) : null,
                        configErrors,
                    }};
                }})()""",
                await_promise=True,
                timeout_sec=20.0,
            )

            if not isinstance(setup, dict) or not setup.get("ok"):
                raise SdkExecutionError(
                    "conversation_setup_failed",
                    f"Failed to create/attach WorkBuddy conversation: {setup}",
                    retryable=True,
                )

            cid = str(setup["cid"])
            created_new = bool(setup.get("createdNew"))
            if on_conversation_created is not None:
                try:
                    on_conversation_created(cid)
                except Exception:
                    pass

            if setup.get("configErrors"):
                if created_new and not req.keep_conversation:
                    self._safe_delete_in_session(session, cid)
                raise SdkExecutionError(
                    "config_rejected",
                    f"WorkBuddy rejected conversation config: {setup['configErrors']}",
                    retryable=False,
                    details={"config_errors": setup["configErrors"]},
                )

            # Phase 2: execute runPrompt and collect TurnResult + request metadata
            deleted = False
            try:
                run_payload = json.dumps(
                    {
                        "cid": cid,
                        "prompt": req.prompt,
                        "clientRequestId": req.client_request_id,
                    },
                    ensure_ascii=False,
                )
                raw_turn = session.evaluate(
                    f"""(async () => {{
                        const args = {run_payload};
                        const conv = await window.wb.conversations.get(args.cid);
                        const turn = await conv.runPrompt(
                            [{{ type: 'text', text: args.prompt }}],
                            {{ clientRequestId: args.clientRequestId }}
                        );
                        const ANSWER_TYPES = new Set(['', 'text', 'output_text', 'markdown']);
                        const REASONING_TYPES = new Set([
                            'reasoning', 'thinking', 'thought', 'think',
                            'reasoning_text', 'reasoning_content', 'thought_process', 'analysis',
                        ]);
                        const isAnswerBlock = (b) => {{
                            if (typeof b === 'string') return b.trim().length > 0;
                            if (!b || typeof b !== 'object') return false;
                            if (b.isThought || b.is_thought || b.isThinking || b.is_thinking || b.thought === true) return false;
                            const t = String(b.type || '').trim().toLowerCase();
                            const ch = String(b.channel || b.category || b.role || '').trim().toLowerCase();
                            if (REASONING_TYPES.has(t) || REASONING_TYPES.has(ch)) return false;
                            if (!ANSWER_TYPES.has(t)) return false;
                            const txt = typeof b.text === 'string' ? b.text : (typeof b.content === 'string' ? b.content : '');
                            return txt.trim().length > 0;
                        }};
                        const hasAnswerContent = (blocks) => Array.isArray(blocks) && blocks.some(isAnswerBlock);
                        const endsWithPendingBlock = (blocks) => {{
                            if (!Array.isArray(blocks) || blocks.length === 0) return false;
                            const last = blocks[blocks.length - 1];
                            if (!last || typeof last !== 'object') return false;
                            const t = String(last.type || '').trim().toLowerCase();
                            return REASONING_TYPES.has(t) || t === 'tool' || t === 'tool_call' || t === 'tool_use' || t === 'tool_result';
                        }};
                        const reqId = turn?.requestId || null;
                        let rq = reqId && typeof conv.getRequest === 'function' ? conv.getRequest(reqId) : null;
                        let resolvedContent = Array.isArray(turn?.content) ? turn.content : [];
                        if (Array.isArray(rq?.assistantMessage?.content) && rq.assistantMessage.content.length >= resolvedContent.length) {{
                            resolvedContent = rq.assistantMessage.content;
                        }}
                        let resolvedResponseModel = turn?.responseModel || rq?.responseModel || null;
                        let resolvedArtifacts = Array.isArray(turn?.artifacts) ? turn.artifacts : [];

                        // WorkBuddy's runPrompt() can settle as soon as state==='completed' before
                        // assistantMessage.content finishes hydrating in renderer state on background
                        // conversations. Hydrate via conv.requests({{resultScope:'page'}}) & loadHistoryUntil(reqId).
                        if ((!hasAnswerContent(resolvedContent) || endsWithPendingBlock(resolvedContent)) && reqId && String(turn?.state || '').toLowerCase() === 'completed') {{
                            let trailingWait = 0;
                            for (let attempt = 0; attempt < 16; attempt++) {{
                                if (typeof conv.requests === 'function') {{
                                    try {{
                                        const page = await conv.requests({{ resultScope: 'page' }});
                                        const items = Array.isArray(page?.items) ? page.items : (Array.isArray(page) ? page : []);
                                        const found = items.find(x => x && (x.id === reqId || x.clientRequestId === args.clientRequestId));
                                        if (found) rq = found;
                                    }} catch {{}}
                                }}
                                if (!rq?.assistantMessage?.content?.length && typeof conv.loadHistoryUntil === 'function') {{
                                    try {{ await conv.loadHistoryUntil(reqId); }} catch {{}}
                                    if (typeof conv.getRequest === 'function') {{
                                        const refetched = conv.getRequest(reqId);
                                        if (refetched) rq = refetched;
                                    }}
                                }}
                                const candidate = rq?.assistantMessage?.content;
                                if (Array.isArray(candidate) && candidate.length >= resolvedContent.length) {{
                                    resolvedContent = candidate;
                                }}
                                if (!resolvedResponseModel && rq?.responseModel) {{
                                    resolvedResponseModel = rq.responseModel;
                                }}
                                if (hasAnswerContent(resolvedContent)) {{
                                    if (!endsWithPendingBlock(resolvedContent)) break;
                                    trailingWait += 1;
                                    if (trailingWait >= 3) break;
                                }}
                                await new Promise(r => setTimeout(r, 350));
                            }}
                        }}

                        if (resolvedArtifacts.length === 0 && rq && typeof rq.getArtifacts === 'function') {{
                            try {{
                                const a = await rq.getArtifacts();
                                if (Array.isArray(a)) resolvedArtifacts = a;
                            }} catch {{}}
                        }}

                        let reqMeta = null;
                        if (rq) {{
                            reqMeta = {{
                                state: rq.state || null,
                                traceId: rq.traceId || null,
                                usage: rq.usage || null,
                                error: rq.error || rq.errorMessage || null,
                            }};
                        }}
                        return {{
                            turn: turn ? {{
                                ...turn,
                                content: resolvedContent,
                                responseModel: resolvedResponseModel,
                                artifacts: resolvedArtifacts,
                            }} : null,
                            reqMeta,
                            quotaError: conv.info?.backgroundQuotaError || null,
                            convState: conv.info?.state || null,
                        }};
                    }})()""",
                    await_promise=True,
                    timeout_sec=float(req.timeout_sec),
                )
            finally:
                if created_new and not req.keep_conversation:
                    deleted = self._safe_delete_in_session(session, cid)

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            if not isinstance(raw_turn, dict) or not isinstance(raw_turn.get("turn"), dict):
                raise SdkExecutionError(
                    "empty_turn_result",
                    f"WorkBuddy runPrompt returned unexpected payload: {raw_turn!r}",
                    retryable=True,
                )

            turn = raw_turn["turn"]
            state = str(turn.get("state") or "unknown")
            text, reasoning_text = _extract_text_from_content(turn.get("content"))
            req_model_obj = turn.get("requestedModel")
            resp_model_obj = turn.get("responseModel")
            requested_model = (
                req_model_obj.get("id")
                if isinstance(req_model_obj, dict)
                else (str(req_model_obj) if req_model_obj else req.model)
            )
            observed_model = (
                resp_model_obj.get("id")
                if isinstance(resp_model_obj, dict)
                else (str(resp_model_obj) if resp_model_obj else None)
            )
            artifacts = turn.get("artifacts") if isinstance(turn.get("artifacts"), list) else []
            quota_err = raw_turn.get("quotaError")
            req_meta = raw_turn.get("reqMeta") if isinstance(raw_turn.get("reqMeta"), dict) else {}
            if reasoning_text:
                req_meta = {**req_meta, "reasoning": reasoning_text}

            req_err_str = str(req_meta.get("error") or "")
            is_quota_text = _looks_like_quota_error(
                text,
                strict_error_field=(state.lower() not in ("completed", "done", "succeeded", "success")),
            )
            if quota_err or is_quota_text or _looks_like_quota_error(req_err_str, strict_error_field=True):
                raise QuotaExhaustedError(
                    text or str(quota_err or req_meta.get("error") or "WorkBuddy account credits exhausted"),
                    details={
                        "requested_model": requested_model,
                        "observed_model": observed_model,
                        "state": state,
                        "conversation_id": cid,
                        "deleted": deleted,
                    },
                )

            if state.lower() in ("cancelled", "canceled", "aborted"):
                raise SdkExecutionError(
                    "cancelled",
                    text or "WorkBuddy conversation turn was cancelled.",
                    retryable=False,
                    details={"state": state, "conversation_id": cid, "deleted": deleted},
                )

            if state.lower() not in ("completed", "done", "succeeded", "success") and not text:
                raise SdkExecutionError(
                    "turn_failed",
                    f"WorkBuddy turn ended in state={state!r} with empty output.",
                    retryable=True,
                    details={"state": state, "req_meta": req_meta, "conversation_id": cid, "deleted": deleted},
                )

            if not text and not artifacts:
                raise SdkExecutionError(
                    "empty_response",
                    "WorkBuddy turn completed but returned empty assistant content after hydration.",
                    retryable=True,
                    details={
                        "state": state,
                        "requested_model": requested_model,
                        "observed_model": observed_model,
                        "req_meta": req_meta,
                        "conversation_id": cid,
                        "deleted": deleted,
                    },
                )

            return TurnOutput(
                text=text,
                state=state,
                conversation_id=cid,
                request_id=str(turn.get("requestId") or ""),
                client_request_id=str(turn.get("clientRequestId") or req.client_request_id),
                requested_model=requested_model,
                observed_model=observed_model,
                artifacts=artifacts,
                deleted=deleted,
                elapsed_ms=elapsed_ms,
                raw_meta=req_meta,
            )

    @staticmethod
    def _safe_delete_in_session(
        session: LoopbackCdpSession,
        conversation_id: str,
        *,
        skip_if_active: bool = True,
    ) -> bool:
        try:
            arg = json.dumps(conversation_id)
            skip_js = "true" if skip_if_active else "false"
            return bool(
                session.evaluate(
                    f"""(async () => {{
                        const cid = {arg};
                        const convs = window.wb && window.wb.conversations;
                        if (!convs || typeof convs.delete !== 'function') return false;
                        if ({skip_js}) {{
                            const activeId =
                                convs.currentId ||
                                convs.current?.info?.id ||
                                convs.current?.id ||
                                null;
                            if (activeId && activeId === cid) {{
                                return false;
                            }}
                        }}
                        await convs.delete(cid);
                        return true;
                    }})()""",
                    await_promise=True,
                    timeout_sec=8.0,
                )
            )
        except Exception:
            return False
