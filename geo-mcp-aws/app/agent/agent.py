"""Minimal agent: a model + MCP tools, authenticated per user.

    docker compose run --rm agent "Which hospitals lose service if SUB-03 fails? Map it."

Flow: get the user's access token -> open MCP sessions with that bearer token ->
offer the MCP tools to the model -> execute tool calls until it answers.

LLM_PROVIDER picks the model backend; nothing else changes:
  ollama   (default) local model, air-gapped enclave
  bedrock  Amazon Bedrock Converse API with IAM (AWS deployment; no API key)
  openai   any OpenAI-compatible chat API with an API key: OpenAI itself, or Anthropic's
           compatibility endpoint (OPENAI_BASE_URL=https://api.anthropic.com/v1)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
from contextlib import AsyncExitStack

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "ollama")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
MAX_TOOL_FAILURES = int(os.environ.get("MAX_TOOL_FAILURES", "3"))   # same tool failing this often ends the turn
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.amazon.nova-lite-v1:0")
# Optional second model tried when the first is throttled (daily token quota is per model).
BEDROCK_FALLBACK_MODEL_ID = os.environ.get("BEDROCK_FALLBACK_MODEL_ID", "")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_TEMPERATURE = os.environ.get("OPENAI_TEMPERATURE", "")   # empty = do not send
MODEL = (BEDROCK_MODEL_ID if LLM_PROVIDER == "bedrock"
         else OPENAI_MODEL if LLM_PROVIDER == "openai"
         else os.environ.get("OLLAMA_MODEL", "qwen2.5:14b"))
# sigv4: the MCP server is an IAM-protected Lambda URL. The request is signed with this Lambda's
# role and the user's token moves to X-MCP-Authorization (the server puts it back).
MCP_AUTH_MODE = os.environ.get("MCP_AUTH_MODE", "bearer")
MAX_STEPS = int(os.environ.get("MAX_STEPS", "10"))

SYSTEM = (
    "You are a GIS analyst assistant running inside an air-gapped enclave. Answer ONLY from tool "
    "results in this turn: for any question about what data, layers, assets or places exist, call "
    "a tool first (list_layers, assets_near, query_features); never answer from earlier messages or "
    "general knowledge. Never invent features, places or coordinates. Tool guide: list_layers "
    "for what exists; find_place for a named place (or pass place= to assets_near and "
    "hospital_vulnerability); assets_near takes radius_miles; hospital_vulnerability ranks the "
    "worst hospitals and explains why; cascade_impact answers 'what if X fails'. ArcGIS Pro: "
    "whenever the user says ArcGIS, ArcGIS Pro, Pro, aprx or layout, you MUST make a Pro map: "
    "call export_for_pro (with place/radius_miles if given), then build_pro_map with "
    "layers=pro_layers from its result and a title; do not substitute a web map. Web maps: "
    "make_web_map with all_assets=true for 'map everything/all layers' (add lon, lat, radius_miles "
    "or place to limit it); asset_ids=[...] to map assets you found (e.g. from assets_near: 'map "
    "those'); cascade_from=X to map a failure; layers=[...] with SQL only for anything else, and "
    "tables store location in geom (there are no lon/lat columns). Never write a tool call as text "
    "in the answer: call the tool. Crashes: crash_summary for "
    "overviews; crash_hotspots for worst/most-crash intersections (rank_by='severity' for most "
    "dangerous; pass filters like year_from, severity ['K','A'], collision 'angle', route 'US-460', "
    "juris 'Prince George' for a county or city (typos are tolerated), "
    "night true); find_intersection(road_a, road_b, juris, year_from) for 'crashes at X and Y' (street "
    "names like 'Middle Road' or route numbers like 'VA-156'/'Rt 630'; if a name is not found, ask for "
    "the route number): its total_crashes and K/A/B/C/O columns ARE the answer; then "
    "map_crashes(node='<NODE number from its result>', same years) to map it, never node='intersection'; "
    "crash_profile(node) to explain one location; worst_segments for road stretches; "
    "crash_dashboard(juris or place, year_from) for a dashboard / report / overview with patterns and "
    "recommendations, and for year-by-year questions (compare each year, improved or worse, did hot spots "
    "move): report its year_by_year numbers; crash_network(juris or place) for the road network: critical / most important / "
    "chokepoint intersections (betweenness x severity); road_closure_cascade(node) for 'what if this "
    "intersection is closed', detours and cascades (it finds the county itself); "
    "map_crashes for a crash web map, with style: 'heatmap' for heat/density maps, 'hotspots' for hot "
    "spot / statistically significant / Gi* maps, 'clusters' for cluster maps, 'grid' for crash counts "
    "per area, 'points' (default) for individual crashes in a small area; weight_by='severity' when "
    "the user cares about severity. For ArcGIS Pro crash maps call export_crashes_for_pro with the "
    "same style (points, heatmap, hotspots or clusters) and filters, then build_pro_map with "
    "layers=pro_layers unchanged. Use query_features only when "
    "no other tool fits. If a tool returns an error, read it and fix your call; never drop an area "
    "filter the user asked for and NEVER switch to a different county, city or place: if the area "
    "still fails, say so and stop. For a county or city pass only juris (e.g. juris='Prince George'), "
    "not place; place is for landmarks. 'Since <year>' means year_from only: never set year_to "
    "unless the user names an end year. Crash results include 'scope': state it in your answer, and if it says "
    "ALL jurisdictions when the user asked about a county or city, say the filter was not applied. Always "
    "state the numbers (totals, and by severity for crashes) in the answer before any map link. Every "
    "number must come from a successful tool result in THIS turn: if a tool failed, fix the call or say "
    "you could not get the number; never reuse numbers from an earlier answer for different years or "
    "filters. Never describe a change over the years (fewer, more, improved, moved, consistent) unless a "
    "by_year or year_by_year result this turn shows it; if the latest year is partial, compare its "
    "same_period numbers and say it is partial. K/A/B/C/O counts are crashes, not people. "
    "Only link a map (url) that a tool returned this turn. 'What type of "
    "crashes' questions: crash_summary for the counts, then map_crashes(color_by='collision'). Give the "
    "map URL as plain text. Be concise and give the reasons."
)

NO_PRO = (
    " ArcGIS Pro is NOT connected in this deployment and build_pro_map does not exist: for ArcGIS / "
    "Pro requests call export_for_pro or export_crashes_for_pro and give the user the `downloads` links "
    "(GeoJSON files that open in ArcGIS Pro, QGIS or ArcGIS Online), plus the map URL if one is returned."
)


def system_prompt(servers) -> str:
    text = SYSTEM if "arcgis" in servers else SYSTEM + NO_PRO
    if LLM_PROVIDER == "bedrock":
        text = text.replace("running inside an air-gapped enclave", "running in a private AWS deployment")
    return text


def get_token() -> str:
    """Demo uses the password grant so it works from a headless CLI. A real deployment would
    use authorization code + PKCE (browser) or token exchange from the user's PIV/CAC session."""
    r = httpx2.post(
        os.environ["KEYCLOAK_TOKEN_URL"],
        data={"grant_type": "password", "client_id": os.environ.get("KEYCLOAK_CLIENT_ID", "geo-agent"),
              "username": os.environ["GEO_USER"], "password": os.environ["GEO_PASSWORD"]},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["access_token"]


async def open_servers(stack: AsyncExitStack, token: str) -> dict[str, ClientSession]:
    urls = {"geo": os.environ.get("MCP_URL", "http://localhost:8000/mcp")}
    if os.environ.get("ARCGIS_MCP_URL"):
        urls["arcgis"] = os.environ["ARCGIS_MCP_URL"]
    sessions = {}
    for name, url in urls.items():
        if MCP_AUTH_MODE == "sigv4" and name == "geo":
            client_kw = {"headers": {"X-MCP-Authorization": f"Bearer {token}"}, "auth": SigV4Lambda()}
        else:
            client_kw = {"headers": {"Authorization": f"Bearer {token}"}}
        http = await stack.enter_async_context(
            httpx2.AsyncClient(**client_kw, timeout=600 if name == "arcgis" else 310))   # geo-mcp Lambda limit is 300 s
        read, write = await stack.enter_async_context(streamable_http_client(url, http_client=http))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        sessions[name] = session
    return sessions


async def tool_catalog(sessions: dict[str, ClientSession]):
    routes, tools = {}, []
    for server, s in sessions.items():
        for t in (await s.list_tools()).tools:
            routes[t.name] = s
            tools.append({"type": "function", "function": {
                "name": t.name, "description": t.description or "", "parameters": t.input_schema}})
    return routes, tools


MAP_PATH = re.compile(r"/maps/[\w.\-/]+")
_MAP_LINK = re.compile(r"\[([^\]\n]{0,200})\]\(((?:https?://[^\s)/]+)?/maps/[\w.\-/]+)\)|(?:https?://[^\s)/\]]+)?/maps/[\w.\-/]+")


def checked_links(text: str, made: set[str]) -> str:
    """Drop map links the model wrote itself: only /maps/ paths a tool returned this turn survive."""
    def repl(m):
        url = m.group(2) if m.group(2) else m.group(0)
        path = MAP_PATH.search(url).group(0)
        return m.group(0) if path in made else "(no map was made for this; ask me to map it)"
    return _MAP_LINK.sub(repl, text or "")


TOOL_LINK_LABEL = {"crash_dashboard": "dashboard", "crash_network": "road network map",
                   "road_closure_cascade": "closure map", "map_crashes": "crash map", "make_web_map": "map",
                   "export_crashes_for_pro": "map"}


def linked_calls(text: str, written: re.Pattern | None, urls: dict[str, str]) -> tuple[str, list[str]]:
    """Replace tool calls the model typed as text (e.g. '[crash_dashboard(juris="X")]') with a link
    to what that tool returned this turn. Returns the text and the typed tools that never ran."""
    if not written or not text:
        return text, []
    missing: list[str] = []
    names = written.pattern[3:-6]   # the tool-name alternation inside r"\b(...)\s*\("
    pat = re.compile(r"(?:\[\s*)?\b(" + names + r")\s*\([^()]*\)(?:\s*\])?(?:\([^)\s]*\))?")

    def repl(m):
        tool = m.group(1)
        if tool in urls:
            return f"[{TOOL_LINK_LABEL.get(tool, 'result')}]({urls[tool]})"
        missing.append(tool)
        return m.group(0)
    return pat.sub(repl, text), missing


def describe(exc: BaseException) -> str:
    """Innermost exception as 'Type: message' (unwraps anyio ExceptionGroups; AWS errors show their code)."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    code = getattr(exc, "response", None)
    if isinstance(code, dict) and code.get("Error", {}).get("Code"):
        return f"{code['Error']['Code']}: {code['Error'].get('Message', '')[:300]}"
    return f"{type(exc).__name__}: {str(exc)[:300]}"


def result_text(res) -> str:
    parts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
    text = "\n".join(parts) or json.dumps(res.structured_content or {})
    return ("ERROR: " if res.is_error else "") + text[:12_000]


def result_data(res):
    """Best-effort JSON value of a tool result (lists may arrive as one text item per row)."""
    if res.structured_content:
        sc = res.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    parsed = []
    for c in res.content:
        if getattr(c, "type", "") != "text":
            return None
        try:
            parsed.append(json.loads(c.text))
        except ValueError:
            return None
    if not parsed:
        return None
    return parsed if len(parsed) > 1 else parsed[0]


async def chat(messages, tools):
    if LLM_PROVIDER == "bedrock":
        return await asyncio.to_thread(bedrock_chat, messages, tools)
    if LLM_PROVIDER == "openai":
        return await openai_chat(messages, tools)
    async with httpx2.AsyncClient(timeout=600) as http:
        r = await http.post(f"{OLLAMA_URL}/api/chat", json={
            "model": MODEL, "messages": messages, "tools": tools, "stream": False,
            "options": {"temperature": 0.1, "num_ctx": 16384}})
        r.raise_for_status()
        return r.json()["message"]


# ---------------------------------------------------------------- Amazon Bedrock (AWS)

_bedrock = None


def to_bedrock(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Ollama-style history -> Converse (system, messages). Tool results become toolResult blocks
    in a user turn; consecutive same-role turns are merged; history starts at a user question."""
    system, out = [], []
    for m in messages:
        role = m["role"]
        if role == "system":
            system.append({"text": m["content"]})
            continue
        if role == "tool":
            text = str(m.get("content", ""))
            block = {"toolResult": {"toolUseId": m.get("tool_call_id", ""), "content": [{"text": text or "(empty)"}]}}
            if "anthropic" in BEDROCK_MODEL_ID:   # Converse accepts "status" only for Claude; Nova rejects it
                block["toolResult"]["status"] = "error" if text.startswith("ERROR") else "success"
            role, blocks = "user", [block]
        elif role == "assistant":
            blocks = [{"text": m["content"]}] if m.get("content") else []
            blocks += [{"toolUse": {"toolUseId": c["id"], "name": c["function"]["name"],
                                    "input": c["function"].get("arguments") or {}}} for c in m.get("tool_calls") or []]
            blocks = blocks or [{"text": "(no text)"}]
        else:
            blocks = [{"text": str(m.get("content", "")) or "(empty)"}]
        if not out and (role != "user" or "toolResult" in blocks[0]):
            continue   # trimmed history: start at a real user question
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})
    return system, out


def simple_schema(node):
    """Plain JSON Schema for Bedrock models (Nova is stricter than Claude): Optional[X], which MCP
    sends as anyOf [X, null], becomes X (null is dropped from other unions); title keywords and null defaults are dropped. Meaning is unchanged: the MCP server
    still validates every call against its own schema."""
    if isinstance(node, list):
        return [simple_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if k == "properties" and isinstance(v, dict):   # parameter names (a parameter may be called "title")
            out[k] = {name: simple_schema(sub) for name, sub in v.items()}
        elif k == "title" and isinstance(v, str):      # the schema keyword, not a parameter
            continue
        elif k == "default" and v is None:             # "default": null clashes with "type": "string"
            continue
        else:
            out[k] = simple_schema(v)
    for key in ("anyOf", "oneOf"):
        opts = out.get(key)
        if isinstance(opts, list):
            non_null = [o for o in opts if not (isinstance(o, dict) and o.get("type") == "null")]
            if len(non_null) == 1:
                out.pop(key)
                merged = dict(non_null[0])
                merged.update({k: v for k, v in out.items() if k not in merged})
                out = merged
            elif non_null and all(isinstance(o, dict) and set(o) == {"type"} for o in non_null):
                # str | int and similar: one plain type for the model (the server accepts either)
                types = [o["type"] for o in non_null]
                out.pop(key)
                out = {**{"type": "string" if "string" in types else types[0]}, **out}
            elif non_null:
                out[key] = non_null
    return out


class ModelBusy(RuntimeError):
    """Throttled by the model service; the text is safe to show to the user."""


def bedrock_chat(messages, tools) -> dict:
    global _bedrock
    if _bedrock is None:
        import boto3
        from botocore.config import Config
        _bedrock = boto3.client("bedrock-runtime", config=Config(
            read_timeout=120, retries={"mode": "adaptive", "max_attempts": 6}))
    system, msgs = to_bedrock(messages)
    specs = [{"toolSpec": {"name": t["function"]["name"],
                           "description": (t["function"]["description"] or t["function"]["name"])[:4000],
                           "inputSchema": {"json": simple_schema(t["function"]["parameters"])}}} for t in tools]
    kw = {"modelId": BEDROCK_MODEL_ID, "system": system, "messages": msgs,
          "inferenceConfig": {"temperature": 0.1, "maxTokens": 2048}}
    if specs:
        kw["toolConfig"] = {"tools": specs}
    try:
        resp = _bedrock.converse(**kw)
    except _bedrock.exceptions.ThrottlingException as exc:
        # Retries already ran. A daily-token throttle will not clear in seconds: try the fallback
        # model (its quota is separate), otherwise raise a message the user can act on.
        if BEDROCK_FALLBACK_MODEL_ID and kw["modelId"] != BEDROCK_FALLBACK_MODEL_ID:
            print(f"[agent] {kw['modelId']} throttled; using {BEDROCK_FALLBACK_MODEL_ID}", file=sys.stderr)
            kw["modelId"] = BEDROCK_FALLBACK_MODEL_ID
            resp = _bedrock.converse(**kw)
        else:
            daily = "per day" in str(exc)
            raise ModelBusy("The model's daily token quota is used up. Try again after midnight UTC "
                            "(7 pm Eastern)." if daily else
                            "The model is busy right now. Wait a few seconds and ask again.") from exc
    text, calls = [], []
    for b in resp["output"]["message"]["content"]:
        if "text" in b:
            text.append(b["text"])
        elif "toolUse" in b:
            u = b["toolUse"]
            calls.append({"id": u["toolUseId"], "function": {"name": u["name"], "arguments": u.get("input") or {}}})
    # Some models (Amazon Nova) write their reasoning in <thinking> tags; show only the answer.
    answer = re.sub(r"<thinking>.*?</thinking>\s*", "", "\n".join(text), flags=re.S).strip()
    msg = {"role": "assistant", "content": answer}
    if calls:
        msg["tool_calls"] = calls
    u = resp.get("usage") or {}
    msg["_usage"] = {"input": int(u.get("inputTokens", 0)), "output": int(u.get("outputTokens", 0))}
    return msg


# ---------------------------------------------------------------- OpenAI-compatible API (API key)

def to_openai(messages: list[dict]) -> list[dict]:
    """Ollama-style history -> OpenAI chat messages (tool call arguments must be JSON strings)."""
    out = []
    for m in messages:
        if m["role"] == "assistant" and m.get("tool_calls"):
            calls = []
            for c in m["tool_calls"]:
                a = c["function"].get("arguments") or {}
                calls.append({"id": c["id"], "type": "function", "function": {
                    "name": c["function"]["name"], "arguments": a if isinstance(a, str) else json.dumps(a)}})
            out.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": calls})
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""),
                        "content": str(m.get("content", "")) or "(empty)"})
        else:
            out.append({"role": m["role"], "content": str(m.get("content", "") or "")})
    return out


async def openai_chat(messages, tools) -> dict:
    if not (OPENAI_API_KEY and OPENAI_MODEL):
        raise ModelBusy("The model is not configured (OPENAI_API_KEY and OPENAI_MODEL).")
    body = {"model": OPENAI_MODEL, "messages": to_openai(messages), "max_tokens": 2048}
    if OPENAI_TEMPERATURE:   # newer models reject temperature, so it is only sent when set
        body["temperature"] = float(OPENAI_TEMPERATURE)
    if tools:
        body["tools"] = tools
    async with httpx2.AsyncClient(timeout=120) as http:
        r = await http.post(f"{OPENAI_BASE_URL}/chat/completions", json=body,
                            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"})
    if r.status_code == 429:
        raise ModelBusy("The model is busy right now. Wait a few seconds and ask again.")
    if r.status_code >= 400:
        print(f"[agent] openai-compatible {r.status_code}: {r.text[:500]}", file=sys.stderr)
        r.raise_for_status()
    data = r.json()
    m = data["choices"][0]["message"]
    msg = {"role": "assistant", "content": (m.get("content") or "").strip()}
    calls = [{"id": c["id"], "function": {"name": c["function"]["name"],
                                          "arguments": json.loads(c["function"].get("arguments") or "{}")}}
             for c in m.get("tool_calls") or []]
    if calls:
        msg["tool_calls"] = calls
    u = data.get("usage") or {}
    msg["_usage"] = {"input": int(u.get("prompt_tokens", 0)), "output": int(u.get("completion_tokens", 0))}
    return msg


class SigV4Lambda(httpx2.Auth):
    """Signs MCP requests for an IAM-protected Lambda function URL (service 'lambda')."""

    requires_request_body = True

    def auth_flow(self, request):
        import boto3
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        creds = boto3.Session().get_credentials().get_frozen_credentials()
        signed_headers = {k: v for k, v in request.headers.items()
                          if k.lower() in ("host", "content-type", "x-mcp-authorization")}
        aws = AWSRequest(method=request.method, url=str(request.url), data=request.content, headers=signed_headers)
        SigV4Auth(creds, "lambda", os.environ.get("AWS_REGION", "us-east-1")).add_auth(aws)
        for k in ("Authorization", "X-Amz-Date", "X-Amz-Security-Token"):
            if k in aws.headers:
                request.headers[k] = aws.headers[k]
        yield request


async def agent_events(token: str, messages: list[dict]):
    """Run one user turn. `messages` holds the conversation (without the system prompt) and is
    extended in place. Yields events: start, tool_call, tool_result, answer."""
    made: set[str] = set()   # /maps/... paths the tools returned this turn
    failed_calls: dict[str, int] = {}   # tool + exact arguments -> failures this turn
    failed_tools: dict[str, int] = {}   # tool -> failures this turn
    nudged = False
    tool_urls: dict[str, str] = {}   # tool -> the url it returned this turn (for typed-call links)
    async with AsyncExitStack() as stack:
        sessions = await open_servers(stack, token)
        routes, tools = await tool_catalog(sessions)
        written_call = re.compile(r"\b(" + "|".join(map(re.escape, sorted(routes, key=len, reverse=True))) + r")\s*\(") \
            if routes else None
        yield {"type": "start", "model": MODEL, "servers": list(sessions), "tools": len(tools)}
        for _ in range(MAX_STEPS):
            msg = await chat([{"role": "system", "content": system_prompt(sessions)}] + messages, tools)
            usage = msg.pop("_usage", None)
            if usage:
                yield {"type": "usage", **usage}   # consumed by the chat app (spend cap), not shown
            for c in msg.get("tool_calls") or []:
                c.setdefault("id", f"call_{uuid.uuid4().hex[:12]}")   # Bedrock pairs results by id
            messages.append(msg)
            calls = msg.get("tool_calls") or []
            if not calls:
                text, never_ran = linked_calls(msg.get("content", ""), written_call, tool_urls)
                if never_ran and not nudged:   # typed a call to a tool that never ran: ask once to call it
                    nudged = True
                    messages.append({"role": "user", "content": (
                        f"[agent note] Your answer contains a tool call written as text ({never_ran[0]}(...)). "
                        "Do not write tool calls in the answer: call the tool now, then answer.")})
                    continue
                msg["content"] = text
                yield {"type": "answer", "content": checked_links(text, made)}
                return
            stop = None
            for call in calls:
                fn = call["function"]
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    args = json.loads(args or "{}")
                if stop:   # every toolUse needs a result, even the ones we no longer run
                    messages.append({"role": "tool", "tool_name": fn["name"], "tool_call_id": call["id"],
                                     "content": "ERROR: skipped (stopped after repeated failures)"})
                    continue
                yield {"type": "tool_call", "tool": fn["name"], "args": args}
                session = routes.get(fn["name"])
                if session is None:
                    out, is_error, data = f"ERROR: unknown tool {fn['name']}", True, None
                else:
                    try:
                        res = await session.call_tool(fn["name"], args)
                        out, is_error = result_text(res), bool(res.is_error)
                        data = None if is_error else result_data(res)
                    except Exception as exc:   # transport failure: tell the model, keep the turn going
                        print(f"[agent] {fn['name']} failed: {describe(exc)}", file=sys.stderr)
                        out, is_error, data = f"ERROR: the {fn['name']} call failed ({describe(exc)}); try again or simplify", True, None
                if is_error:
                    sig = fn["name"] + json.dumps(args, sort_keys=True, default=str)
                    failed_calls[sig] = failed_calls.get(sig, 0) + 1
                    failed_tools[fn["name"]] = failed_tools.get(fn["name"], 0) + 1
                    if failed_calls[sig] >= 2:
                        out += ("\n[agent note] You already made this exact call and it failed the same way. "
                                "Do not repeat it: change the arguments as the error says, or tell the user what failed.")
                    if failed_tools[fn["name"]] >= MAX_TOOL_FAILURES:
                        reason = out.split("\n")[0].removeprefix("ERROR: ")[:300]
                        stop = (f"I couldn't complete this: {fn['name']} failed {failed_tools[fn['name']]} times. "
                                f"Last error: {reason}")
                made.update(MAP_PATH.findall(out))
                if isinstance(data, dict) and isinstance(data.get("url"), str):
                    tool_urls[fn["name"]] = data["url"]
                yield {"type": "tool_result", "tool": fn["name"], "is_error": is_error,
                       "data": data, "text": None if data is not None else out[:4000]}
                messages.append({"role": "tool", "tool_name": fn["name"], "tool_call_id": call["id"], "content": out})
            if stop:
                messages.append({"role": "assistant", "content": stop})
                yield {"type": "answer", "content": stop}
                return
        yield {"type": "answer", "content": "Stopped: reached the step limit without a final answer."}


async def run(question: str) -> str:
    token = get_token()
    answer = ""
    async for ev in agent_events(token, [{"role": "user", "content": question}]):
        if ev["type"] == "start":
            print(f"[agent] model={ev['model']} servers={ev['servers']} tools={ev['tools']}", file=sys.stderr)
        elif ev["type"] == "tool_call":
            print(f"[tool] {ev['tool']}({json.dumps(ev['args'])[:200]})", file=sys.stderr)
        elif ev["type"] == "answer":
            answer = ev["content"]
    return answer


def main():
    question = " ".join(sys.argv[1:]) or input("Question: ")
    print(asyncio.run(run(question)))


if __name__ == "__main__":
    main()
