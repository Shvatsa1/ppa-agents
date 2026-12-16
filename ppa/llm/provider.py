"""Model access, provider-agnostic (CLAUDE.md section 2.7; KICKOFF Step 2).

Every model call in the system goes through `LLMClient.complete()`:

    client = get_client(on_call=...)                      # provider chosen by LLM_PROVIDER in .env
    result = client.complete(LLMRequest(agent="data_entry", purpose="map rows",
                                        system_prompt_file=PROMPT, user_content=text,
                                        schema=MappingBatch, role="mapping", cwd=call_dir))
    result.data          # validated pydantic instance

`LLMClient` owns validation and retries (up to 2, feeding the validation error back) and logs one
record per attempt. Providers do exactly one attempt each:

* claude_code — headless `claude -p` subprocess, prompt on stdin, clean per-call cwd, no tools,
  one turn, no session persistence, per-call budget cap. GT's Claude Code settings and hooks stay
  in force: we never pass --bare, --dangerously-skip-permissions or --setting-sources.
* anthropic   — official SDK, `messages.parse(output_format=Schema)`.
* azure_openai / openai_compat — official `openai` SDK, Chat Completions with a JSON-schema response format.
* mock        — canned responses for tests and offline demos.

A policy denial or refusal raises PolicyDenied and is never retried with reworded content.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, ValidationError

from ppa.config import file_setting, setting

Role = Literal["mapping", "judgement"]

# Claude Code CLI aliases per role (CLAUDE.md 2.7). The anthropic provider maps them to model IDs.
DEFAULT_ALIASES = {"mapping": "sonnet", "judgement": "opus"}
ANTHROPIC_MODEL_IDS = {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5", "haiku": "claude-haiku-5-5"}
# $ per 1M tokens (input, output) for cost logging on the anthropic provider.
ANTHROPIC_PRICES = {"claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0),
                    "claude-haiku-5-5": (0.10, 0.50)}

POLICY_MARKERS = re.compile(r"\b(policy|blocked by hook|hook (?:blocked|denied)|not permitted|"
                            r"permission denied|denied by|usage policy)\b", re.IGNORECASE)


class LLMError(Exception):
    pass


class PolicyDenied(LLMError):
    """The call was refused by policy (GT's Claude Code hooks/settings, or a model refusal)."""


@dataclass
class LLMRequest:
    agent: str
    purpose: str
    user_content: str
    schema: type[BaseModel]
    cwd: Path
    role: Role = "mapping"
    system_prompt: str | None = None
    system_prompt_file: Path | None = None
    model: str | None = None                     # overrides the role default
    max_budget_usd: float | None = None
    web: bool = False                            # let the model search the web (OpenAI's own endpoint only)
    images: list = field(default_factory=list)   # PNG bytes shown with the prompt (a scanned page); not Claude Code
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])


def _validate(schema: type[BaseModel], payload):
    """Validate the reply. A text longer than its field allows (a quote copied in full) is cut to the limit rather
    than failing the whole reply; every other fault fails as before."""
    try:
        return schema.model_validate(payload)
    except ValidationError as exc:
        errs = exc.errors()
        if not errs or any(e.get("type") != "string_too_long" for e in errs) or not isinstance(payload, (dict, list)):
            raise
        import copy
        fixed = copy.deepcopy(payload)
        for e in errs:
            node, loc = fixed, list(e["loc"])
            try:
                for k in loc[:-1]:
                    node = node[k]
                limit = int((e.get("ctx") or {}).get("max_length") or 0)
                if limit and isinstance(node[loc[-1]], str):
                    node[loc[-1]] = node[loc[-1]][:limit]
            except (KeyError, IndexError, TypeError):
                raise exc
        return schema.model_validate(fixed)


def _with_images(prompt: str, images: list, kind: str):
    """The user message: the prompt alone, or the page images followed by the prompt."""
    if not images:
        return prompt
    import base64
    parts = []
    for img in images:
        data = base64.b64encode(img).decode("ascii")
        parts.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}
                     if kind == "anthropic" else
                     {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}})
    parts.append({"type": "text", "text": prompt})
    return parts


@dataclass
class RawResult:
    """What a provider returns for one attempt: either parsed JSON or text to parse."""
    payload: Any = None                          # already-structured output, if the provider had it
    text: str = ""
    model: str = ""
    cost_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    duration_ms: int | None = None
    session_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResult:
    data: BaseModel
    raw: RawResult
    attempts: int
    total_cost_usd: float


class Provider(Protocol):
    name: str

    def attempt(self, req: LLMRequest, prompt: str, schema_json: dict) -> RawResult: ...

    def describe(self) -> dict: ...


# --------------------------------------------------------------------------- client

def build_prompt(req: LLMRequest, schema_json: dict, feedback: str | None = None) -> str:
    parts = [req.user_content.rstrip(), "",
             "Reply with ONE JSON object only — no prose, no code fences — matching this JSON Schema:",
             json.dumps(schema_json, separators=(",", ":"))]
    if feedback:
        parts += ["", "Your previous reply was rejected by the validator:", feedback[:1500],
                  "Reply again with corrected JSON only."]
    return "\n".join(parts)


def extract_json(text: str) -> Any:
    """Parse JSON from model text, tolerating code fences or a short preamble."""
    t = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.DOTALL)
    if fence:
        t = fence.group(1).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        start, end = t.find(open_c), t.rfind(close_c)
        if start != -1 and end > start:
            try:
                return json.loads(t[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError("model reply contained no parseable JSON")


class LLMClient:
    def __init__(self, provider: Provider, on_call: Callable[[dict], None] | None = None,
                 max_retries: int = 2):
        self.provider = provider
        self.on_call = on_call or (lambda rec: None)
        self.max_retries = max_retries

    def complete(self, req: LLMRequest) -> LLMResult:
        req.cwd.mkdir(parents=True, exist_ok=True)
        schema_json = req.schema.model_json_schema()
        feedback: str | None = None
        total_cost = 0.0
        for attempt in range(1, self.max_retries + 2):
            prompt = build_prompt(req, schema_json, feedback)
            t0 = time.monotonic()
            record = {"agent": req.agent, "purpose": req.purpose, "call_id": req.call_id,
                      "attempt": attempt, "provider": self.provider.name, "role": req.role}
            try:
                raw = self._attempt_logged(req, attempt, prompt, schema_json)
            except PolicyDenied as exc:
                self._log(req, record | {"ok": False, "policy_denied": True, "error": str(exc)[:500],
                                         "duration_ms": int((time.monotonic() - t0) * 1000)})
                raise
            except LLMError as exc:
                self._log(req, record | {"ok": False, "error": str(exc)[:500],
                                         "duration_ms": int((time.monotonic() - t0) * 1000)})
                # the per-call spending cap was hit (e.g. the first call of a session pays for Claude Code's
                # own setup): one retry with double the cap, then give up
                if "max_budget" in str(exc) and attempt == 1:
                    req.max_budget_usd = 2 * (req.max_budget_usd or float(setting("LLM_MAX_BUDGET_USD_PER_CALL", "0.50")))
                    continue
                raise
            total_cost += raw.cost_usd or 0.0
            record |= {"model": raw.model, "cost_usd": raw.cost_usd, "input_tokens": raw.input_tokens,
                       "output_tokens": raw.output_tokens, "cache_read_tokens": raw.cache_read_tokens,
                       "duration_ms": raw.duration_ms or int((time.monotonic() - t0) * 1000)}
            try:
                payload = raw.payload if raw.payload is not None else extract_json(raw.text)
                data = _validate(req.schema, payload)
            except (ValidationError, LLMError) as exc:
                feedback = str(exc)
                self._log(req, record | {"ok": False, "error": f"validation: {feedback[:300]}"})
                if attempt > self.max_retries:
                    raise LLMError(f"{req.agent}/{req.purpose}: invalid output after {attempt} attempts: "
                                   f"{feedback[:300]}") from exc
                continue
            self._log(req, record | {"ok": True})
            return LLMResult(data=data, raw=raw, attempts=attempt, total_cost_usd=total_cost)
        raise AssertionError("unreachable")

    def _attempt_logged(self, req: LLMRequest, attempt: int, prompt: str, schema_json: dict) -> RawResult:
        """One provider attempt, with the exchange written verbatim whether it succeeds or fails."""
        try:
            if req.web and self.provider.name not in ("openai_compat", "azure_openai", "mock"):
                raise LLMError(f"web search is not available with {self.provider.name}")
            if req.images and self.provider.name not in ("openai_compat", "azure_openai", "anthropic", "mock"):
                raise LLMError(f"page images cannot be read with {self.provider.name}")
            raw = self.provider.attempt(req, prompt, schema_json)
        except Exception as exc:
            self._exchange(req, attempt, prompt, schema_json, error=f"{type(exc).__name__}: {exc}")
            raise
        self._exchange(req, attempt, prompt, schema_json, raw=raw)
        return raw

    def _exchange(self, req: LLMRequest, attempt: int, prompt: str, schema_json: dict,
                  raw: RawResult | None = None, error: str | None = None) -> None:
        """Write the exchange verbatim (system prompt, prompt, schema, raw reply or error) to
        <cwd>/exchanges/<call_id>-<attempt>.json, before any parsing. Never raises: a logger must not
        break the call it observes."""
        try:
            system = req.system_prompt
            if system is None and req.system_prompt_file:
                system = Path(req.system_prompt_file).read_text(encoding="utf-8")
            rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "agent": req.agent, "purpose": req.purpose,
                   "call_id": req.call_id, "attempt": attempt, "provider": self.provider.name,
                   "role": req.role, "system_prompt": system, "prompt": prompt, "schema": schema_json,
                   "error": error}
            if req.images:            # the images themselves, beside the exchange
                d = Path(req.cwd) / "exchanges"
                d.mkdir(parents=True, exist_ok=True)
                rec["images"] = []
                for k, img in enumerate(req.images):
                    f = d / f"{req.call_id}-{attempt}-image{k}.png"
                    f.write_bytes(img)
                    rec["images"].append(f.name)
            if raw is not None:
                rec |= {"model": raw.model, "raw_text": raw.text, "raw_payload": raw.payload,
                        "extra": raw.extra}
            d = req.cwd / "exchanges"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{req.call_id}-{attempt}.json").write_text(json.dumps(rec, indent=1, default=str),
                                                             encoding="utf-8")
        except Exception:
            pass

    def _log(self, req: LLMRequest, record: dict) -> None:
        with (req.cwd / "calls.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
        self.on_call(record)


# --------------------------------------------------------------------------- claude_code

def resolve_claude_executable(override: str | None = None) -> tuple[str, str]:
    """Return (path, kind) where kind is 'exe' (accepts --json-schema safely) or 'cmd'.

    Windows: prefer claude.exe, then claude.cmd. Never a .ps1 (PowerShell scripts are disabled).
    """
    override = override or setting("CLAUDE_CODE_PATH")
    if override:
        p = Path(override)
        if not p.exists():
            raise LLMError(f"CLAUDE_CODE_PATH does not exist: {override}")
        if p.suffix.lower() == ".ps1":
            raise LLMError("CLAUDE_CODE_PATH points to a .ps1; use claude.cmd or claude.exe instead")
        return str(p), ("cmd" if p.suffix.lower() in (".cmd", ".bat") else "exe")
    if sys.platform == "win32":
        for name in ("claude.exe", "claude.cmd"):
            found = shutil.which(name)
            if found:
                return found, ("exe" if name.endswith(".exe") else "cmd")
        raise LLMError("Claude Code not found on PATH (looked for claude.exe, claude.cmd). "
                       "Set CLAUDE_CODE_PATH in local\\.env.")
    found = shutil.which("claude")
    if not found:
        raise LLMError("Claude Code ('claude') not found on PATH. Set CLAUDE_CODE_PATH in local/.env.")
    return found, "exe"


class ClaudeCodeProvider:
    name = "claude_code"

    def __init__(self, executable: str | None = None, timeout_s: float | None = None):
        self.exe, self.kind = resolve_claude_executable(executable)
        self.timeout_s = timeout_s or float(setting("LLM_TIMEOUT_SECONDS", "180"))

    def describe(self) -> dict:
        return {"provider": self.name, "executable": self.exe, "kind": self.kind}

    def build_args(self, req: LLMRequest, schema_json: dict, system_file: Path) -> list[str]:
        model = req.model or setting(f"LLM_MODEL_{req.role.upper()}") or DEFAULT_ALIASES[req.role]
        budget = req.max_budget_usd or float(setting("LLM_MAX_BUDGET_USD_PER_CALL", "0.50"))
        # The schema always travels in the prompt (build_prompt) and is validated with pydantic.
        # --json-schema is opt-in: Claude Code answers it through an internal tool turn, so it needs
        # --max-turns 2 and cost far more in testing; it is also unsafe through claude.cmd quoting.
        use_flag = self.kind == "exe" and str(setting("CLAUDE_CODE_JSON_SCHEMA", "0")).lower() in ("1", "true", "yes")
        args = [self.exe, "-p", "--output-format", "json",
                "--system-prompt-file", str(system_file),
                "--tools", "",
                "--max-turns", "2" if use_flag else "1",
                "--model", model,
                "--no-session-persistence",
                "--max-budget-usd", f"{budget:.2f}"]
        if use_flag:
            args += ["--json-schema", json.dumps(schema_json, separators=(",", ":"))]
        return args

    def attempt(self, req: LLMRequest, prompt: str, schema_json: dict) -> RawResult:
        system_file = req.system_prompt_file
        if system_file is None:
            system_file = req.cwd / "system_prompt.md"
            system_file.write_text(req.system_prompt or "You return JSON only.", encoding="utf-8")
        args = self.build_args(req, schema_json, Path(system_file).resolve())
        env = dict(os.environ)
        for key, env_key in (("HTTPS_PROXY", "HTTPS_PROXY"), ("CA_BUNDLE", "NODE_EXTRA_CA_CERTS")):
            val = setting(key)
            if val:
                env[env_key] = val
        key = file_setting("ANTHROPIC_API_KEY")      # a key in local/.env beats a stale one in the shell profile
        if key:
            env["ANTHROPIC_API_KEY"] = key
        t0 = time.monotonic()
        try:
            proc = subprocess.run(args, input=prompt, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", cwd=str(req.cwd), env=env, timeout=self.timeout_s,
                                  shell=False)
        except subprocess.TimeoutExpired as exc:
            raise LLMError(f"claude timed out after {self.timeout_s:.0f}s") from exc
        except OSError as exc:
            raise LLMError(f"could not start claude: {exc}") from exc
        wall_ms = int((time.monotonic() - t0) * 1000)
        return self.parse_output(proc.stdout, proc.stderr, proc.returncode, wall_ms)

    @staticmethod
    def parse_output(stdout: str, stderr: str, returncode: int, wall_ms: int) -> RawResult:
        try:
            obj = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else None
        except json.JSONDecodeError:
            obj = None
        if not isinstance(obj, dict):
            detail = (stderr or stdout or "").strip()[-800:]
            if POLICY_MARKERS.search(detail):
                raise PolicyDenied(detail)
            raise LLMError(f"claude exited {returncode} without a JSON result: {detail}")
        usage = obj.get("usage") or {}
        model_usage = obj.get("modelUsage") or {}
        raw = RawResult(
            payload=obj.get("structured_output"),
            text=obj.get("result") or "",
            model=",".join(model_usage.keys()) if isinstance(model_usage, dict) else "",
            cost_usd=obj.get("total_cost_usd"),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cache_read_tokens=usage.get("cache_read_input_tokens"),
            duration_ms=obj.get("duration_ms") or wall_ms,
            session_id=obj.get("session_id"),
            extra={"subtype": obj.get("subtype"), "num_turns": obj.get("num_turns")},
        )
        if obj.get("is_error"):
            msg = raw.text or str(obj.get("subtype") or "error")
            if POLICY_MARKERS.search(msg):
                raise PolicyDenied(msg[:800])
            raise LLMError(f"claude returned an error: {msg[:800]}")
        return raw


# --------------------------------------------------------------------------- anthropic SDK

class AnthropicProvider:
    name = "anthropic"

    def __init__(self):
        import anthropic  # imported lazily: only needed when this provider is selected
        self._anthropic = anthropic
        kwargs: dict[str, Any] = {}
        proxy, ca = setting("HTTPS_PROXY"), setting("CA_BUNDLE")
        if proxy or ca:
            http_kwargs: dict[str, Any] = {}
            if proxy:
                http_kwargs["proxy"] = proxy
            if ca:
                http_kwargs["verify"] = ca
            kwargs["http_client"] = anthropic.DefaultHttpxClient(**http_kwargs)
        # Credentials resolve from the environment (ANTHROPIC_API_KEY or an `ant auth login` profile).
        key = setting("ANTHROPIC_API_KEY")
        if key:
            kwargs["api_key"] = key
        self.client = anthropic.Anthropic(**kwargs)

    def describe(self) -> dict:
        return {"provider": self.name}

    def attempt(self, req: LLMRequest, prompt: str, schema_json: dict) -> RawResult:
        alias = req.model or setting(f"LLM_MODEL_{req.role.upper()}") or DEFAULT_ALIASES[req.role]
        model = ANTHROPIC_MODEL_IDS.get(alias, alias)
        system = req.system_prompt
        if system is None and req.system_prompt_file:
            system = Path(req.system_prompt_file).read_text(encoding="utf-8")
        a = self._anthropic
        t0 = time.monotonic()
        try:
            resp = self.client.messages.parse(
                model=model, max_tokens=16000, system=system or "You return JSON only.",
                messages=[{"role": "user", "content": _with_images(prompt, req.images, "anthropic")}],
                output_format=req.schema)
        except a.PermissionDeniedError as exc:
            raise PolicyDenied(str(exc)) from exc
        except a.APIStatusError as exc:
            raise LLMError(f"anthropic API error {exc.status_code}: {exc.message}") from exc
        except a.APIConnectionError as exc:
            raise LLMError(f"anthropic connection error: {exc}") from exc
        if resp.stop_reason == "refusal":
            raise PolicyDenied(f"model refused ({getattr(resp.stop_details, 'category', None)})")
        u = resp.usage
        price_in, price_out = ANTHROPIC_PRICES.get(model, (0.0, 0.0))
        cost = (u.input_tokens * price_in + u.output_tokens * price_out) / 1e6
        parsed = resp.parsed_output
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return RawResult(payload=parsed.model_dump() if parsed is not None else None, text=text,
                         model=model, cost_usd=round(cost, 6), input_tokens=u.input_tokens,
                         output_tokens=u.output_tokens,
                         cache_read_tokens=getattr(u, "cache_read_input_tokens", None),
                         duration_ms=int((time.monotonic() - t0) * 1000))


# --------------------------------------------------------------------------- OpenAI / Azure OpenAI / compatible

CLAUDE_ALIASES = set(DEFAULT_ALIASES.values()) | set(ANTHROPIC_MODEL_IDS)


class OpenAIProvider:
    """Chat Completions through the official `openai` SDK.

    * openai_compat — api.openai.com, or any server speaking the same API (vLLM, Ollama, Groq, a GT
      gateway) via OPENAI_COMPAT_BASE_URL. Model ids come from LLM_MODEL_MAPPING / LLM_MODEL_JUDGEMENT.
    * azure_openai  — AzureOpenAI client; the "model" is the deployment name: AZURE_OPENAI_DEPLOYMENT_
      MAPPING / _JUDGEMENT, falling back to AZURE_OPENAI_DEPLOYMENT.

    Structured output: OPENAI_RESPONSE_FORMAT = json_schema (default; non-strict, so pydantic schemas
    with maxLength/$defs pass unchanged) | json_object (widest server support) | none. The schema also
    travels in the prompt and pydantic validates the reply, so every mode ends in the same check.
    No temperature is sent: reasoning models (o-series, gpt-5) reject it.
    """

    def __init__(self, kind: Literal["openai_compat", "azure_openai"]):
        import openai  # lazily: only needed when this provider is selected
        self._openai = openai
        self.name = kind
        kwargs: dict[str, Any] = {}
        proxy, ca = setting("HTTPS_PROXY"), setting("CA_BUNDLE")
        if proxy or ca:
            http_kwargs: dict[str, Any] = {}
            if proxy:
                http_kwargs["proxy"] = proxy
            if ca:
                http_kwargs["verify"] = ca
            kwargs["http_client"] = openai.DefaultHttpxClient(**http_kwargs)
        timeout = float(setting("LLM_TIMEOUT_SECONDS", "180"))
        if kind == "azure_openai":
            endpoint, key = setting("AZURE_OPENAI_ENDPOINT"), setting("AZURE_OPENAI_API_KEY")
            if not endpoint:
                raise LLMError("AZURE_OPENAI_ENDPOINT is not set")
            if not key and not setting("AZURE_OPENAI_AD_TOKEN"):
                raise LLMError("set AZURE_OPENAI_API_KEY, or AZURE_OPENAI_AD_TOKEN for Entra ID sign-in")
            self.client = openai.AzureOpenAI(
                azure_endpoint=endpoint, api_key=key or None, timeout=timeout,
                api_version=setting("AZURE_OPENAI_API_VERSION", "2024-10-21"), **kwargs)
        else:
            self.client = openai.OpenAI(base_url=setting("OPENAI_COMPAT_BASE_URL") or None,
                                        api_key=setting("OPENAI_COMPAT_API_KEY") or setting("OPENAI_API_KEY")
                                        or "not-needed", timeout=timeout, **kwargs)
        self.response_format = (setting("OPENAI_RESPONSE_FORMAT", "json_schema") or "json_schema").lower()
        self.token_param = setting("OPENAI_TOKEN_PARAM", "max_completion_tokens") or "max_completion_tokens"

    def describe(self) -> dict:
        return {"provider": self.name, "base_url": str(getattr(self.client, "base_url", "")),
                "response_format": self.response_format}

    def model_for(self, req: LLMRequest) -> str:
        role = req.role.upper()
        if self.name == "azure_openai":
            model = (req.model or setting(f"AZURE_OPENAI_DEPLOYMENT_{role}") or setting("AZURE_OPENAI_DEPLOYMENT"))
            if not model:
                raise LLMError(f"no Azure deployment for role '{req.role}': set AZURE_OPENAI_DEPLOYMENT")
            return model
        model = req.model or setting(f"LLM_MODEL_{role}")
        if not model or model in CLAUDE_ALIASES:
            raise LLMError(f"LLM_MODEL_{role} must name a model this endpoint serves (got '{model}'); "
                           "the Claude aliases only apply to claude_code and anthropic")
        return model

    def _response_format(self, req: LLMRequest, schema_json: dict) -> dict | None:
        if self.response_format == "json_object":
            return {"type": "json_object"}
        if self.response_format == "json_schema":
            return {"type": "json_schema", "json_schema": {
                "name": re.sub(r"[^A-Za-z0-9_-]", "_", req.schema.__name__)[:64],
                "schema": schema_json, "strict": False}}
        return None

    def _attempt_web(self, req: LLMRequest, prompt: str) -> RawResult:
        """The Responses API with its web search tool. The pages it cited are kept in `extra` (logged)."""
        model = self.model_for(req)
        system = req.system_prompt
        if system is None and req.system_prompt_file:
            system = Path(req.system_prompt_file).read_text(encoding="utf-8")
        t0 = time.monotonic()
        try:
            resp = self.client.responses.create(model=model, instructions=system or "You return JSON only.",
                                                input=prompt, tools=[{"type": "web_search"}],
                                                max_output_tokens=16000)
        except self._openai.PermissionDeniedError as exc:
            raise PolicyDenied(str(exc)) from exc
        except self._openai.APIError as exc:
            raise LLMError(f"{self.name} web search failed: {str(exc)[:500]}") from exc
        if getattr(resp, "status", "completed") != "completed":
            raise LLMError(f"{self.name} web search did not complete ({resp.status})")
        items = [i.model_dump() if hasattr(i, "model_dump") else i for i in resp.output or []]
        u = resp.usage
        return RawResult(text=resp.output_text or "", model=resp.model or model,
                         input_tokens=u.input_tokens if u else None, output_tokens=u.output_tokens if u else None,
                         duration_ms=int((time.monotonic() - t0) * 1000), extra={"output": items})

    def attempt(self, req: LLMRequest, prompt: str, schema_json: dict) -> RawResult:
        if req.web:
            return self._attempt_web(req, prompt)
        model = self.model_for(req)
        system = req.system_prompt
        if system is None and req.system_prompt_file:
            system = Path(req.system_prompt_file).read_text(encoding="utf-8")
        kwargs: dict[str, Any] = {
            "model": model, self.token_param: 16000,
            "messages": [{"role": "system", "content": system or "You return JSON only."},
                         {"role": "user", "content": _with_images(prompt, req.images, "openai")}]}
        fmt = self._response_format(req, schema_json)
        if fmt:
            kwargs["response_format"] = fmt
        o = self._openai
        t0 = time.monotonic()
        try:
            resp = self.client.chat.completions.create(**kwargs)
        except o.PermissionDeniedError as exc:
            raise PolicyDenied(str(exc)) from exc
        except o.BadRequestError as exc:
            # Azure returns its content filter as a 400 with code content_filter
            detail = f"{exc} {getattr(exc, 'code', '')} {getattr(exc, 'body', '')}"
            if "content_filter" in detail or "content management policy" in detail.lower():
                raise PolicyDenied(str(exc)[:800]) from exc
            raise LLMError(f"{self.name} API error 400: {str(exc)[:500]}") from exc
        except o.APIStatusError as exc:
            raise LLMError(f"{self.name} API error {exc.status_code}: {str(exc)[:500]}") from exc
        except o.APIConnectionError as exc:
            raise LLMError(f"{self.name} connection error: {exc}") from exc
        if not resp.choices:
            raise LLMError(f"{self.name} returned no choices")
        choice = resp.choices[0]
        msg = choice.message
        if getattr(msg, "refusal", None):
            raise PolicyDenied(f"model refused: {msg.refusal[:500]}")
        if choice.finish_reason == "content_filter":
            raise PolicyDenied("reply withheld by the provider's content filter")
        if choice.finish_reason == "length":
            raise LLMError(f"{self.name} reply cut off at the token limit")
        u = resp.usage
        cost = None
        p_in, p_out = setting("OPENAI_PRICE_IN_PER_M"), setting("OPENAI_PRICE_OUT_PER_M")
        if u and p_in and p_out:
            cost = round((u.prompt_tokens * float(p_in) + u.completion_tokens * float(p_out)) / 1e6, 6)
        details = getattr(u, "prompt_tokens_details", None) if u else None
        return RawResult(text=msg.content or "", model=resp.model or model, cost_usd=cost,
                         input_tokens=u.prompt_tokens if u else None,
                         output_tokens=u.completion_tokens if u else None,
                         cache_read_tokens=getattr(details, "cached_tokens", None),
                         duration_ms=int((time.monotonic() - t0) * 1000),
                         extra={"finish_reason": choice.finish_reason})


# --------------------------------------------------------------------------- mock

class MockProvider:
    """Returns canned payloads. `responses` maps purpose -> payload (or list of payloads, consumed
    in order, so tests can simulate an invalid first reply followed by a valid one)."""
    name = "mock"

    def __init__(self, responses: dict[str, Any] | Callable[[LLMRequest], Any] | None = None):
        self.responses = responses or {}
        self.calls: list[LLMRequest] = []

    def describe(self) -> dict:
        return {"provider": self.name}

    def attempt(self, req: LLMRequest, prompt: str, schema_json: dict) -> RawResult:
        self.calls.append(req)
        if callable(self.responses):
            payload = self.responses(req)
        else:
            payload = self.responses.get(req.purpose)
            if isinstance(payload, list):
                payload = payload.pop(0) if payload else None
        if isinstance(payload, Exception):
            raise payload
        if payload is None:
            raise LLMError(f"mock provider has no response for purpose '{req.purpose}'")
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return RawResult(text=text, model="mock", cost_usd=0.0, input_tokens=len(prompt) // 4,
                         output_tokens=len(text) // 4, duration_ms=1)


# --------------------------------------------------------------------------- factory

def get_provider(name: str | None = None) -> Provider:
    name = (name or setting("LLM_PROVIDER", "claude_code") or "claude_code").lower()
    if name == "claude_code":
        return ClaudeCodeProvider()
    if name == "anthropic":
        return AnthropicProvider()
    if name == "mock":
        return MockProvider()
    if name in ("azure_openai", "openai_compat", "openai"):
        return OpenAIProvider("openai_compat" if name == "openai" else name)
    raise LLMError(f"unknown LLM_PROVIDER '{name}'")


def get_client(name: str | None = None, on_call: Callable[[dict], None] | None = None) -> LLMClient:
    return LLMClient(get_provider(name), on_call=on_call)
