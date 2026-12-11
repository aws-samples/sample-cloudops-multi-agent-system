"""Live mode: invoke the deployed supervisor (AG-UI + JWT) or a domain router
(SigV4), then collect its telemetry.

Scenarios are read-only questions; nothing here mutates the AWS resources the
agents inspect. Invocations still behave like normal user traffic: they write
conversation turns to AgentCore Memory, emit telemetry, and incur Bedrock,
AgentCore, and CloudWatch charges (see docs/evaluations.md).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from evals.scenarios import Scenario
from evals.telemetry import summarize

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
AWS_SPANS_LOG_GROUP = "aws/spans"


# ---------------------------------------------------------------------------
# Deployment discovery
# ---------------------------------------------------------------------------


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _tf_output(name: str, as_json: bool = False) -> Any:
    args = ["terraform", f"-chdir={REPO_ROOT / 'terraform'}", "output", "-no-color"]
    args += ["-json", name] if as_json else ["-raw", name]
    try:
        raw = subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {} if as_json else ""
    raw = re.sub(r"(?s)╷.*?╵", "", raw).strip()
    if as_json:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}
    lines = [l for l in raw.splitlines() if l and not l.startswith(("Warning:", "│"))]
    return lines[0] if lines else ""


@dataclass(frozen=True)
class Deployment:
    region: str
    supervisor_url: str
    supervisor_runtime_id: str
    supervisor_endpoint: str
    cognito_client_id: str
    child_runtime_ids: dict[str, str]
    child_endpoints: dict[str, str]

    def log_group(self, runtime_id: str, endpoint: str) -> str:
        return f"/aws/bedrock-agentcore/runtimes/{runtime_id}-{endpoint}"

    @property
    def supervisor_log_group(self) -> str:
        return self.log_group(self.supervisor_runtime_id, self.supervisor_endpoint)

    def child_log_groups(self) -> dict[str, str]:
        return {
            name: self.log_group(rid, self.child_endpoints.get(name, "DEFAULT"))
            for name, rid in self.child_runtime_ids.items()
        }

    # ``child_runtime_ids`` holds every non-supervisor agent found (routers and
    # workers), keyed by hierarchy name.

    @property
    def supervisor_arn(self) -> str:
        return unquote(self.supervisor_url.split("/runtimes/", 1)[1].split("/invocations", 1)[0])

    def runtime_arn(self, agent: str) -> str:
        if agent == "supervisor":
            return self.supervisor_arn
        return f"{self.supervisor_arn.rsplit('/', 1)[0]}/{self.child_runtime_ids[agent]}"

    def endpoint_for(self, agent: str) -> str:
        return self.supervisor_endpoint if agent == "supervisor" else self.child_endpoints.get(agent, "DEFAULT")

    def log_group_for(self, agent: str) -> str:
        if agent == "supervisor":
            return self.supervisor_log_group
        return self.log_group(self.child_runtime_ids[agent], self.endpoint_for(agent))


def discover_deployment(region: str | None = None) -> Deployment:
    """Read the deployed stack's identifiers from Terraform outputs."""
    _load_env_file(REPO_ROOT / ".env")
    _load_env_file(REPO_ROOT / "scripts" / ".env")
    region = region or os.environ.get("AWS_REGION", "us-east-1")
    url = _tf_output("supervisor_url")
    if not url:
        raise RuntimeError("No deployed stack found: terraform output 'supervisor_url' is empty")
    arn = unquote(url.split("/runtimes/", 1)[1].split("/invocations", 1)[0])
    runtime_id = arn.rsplit("/", 1)[-1]
    endpoint = _tf_output("endpoint_name") or "DEFAULT"
    return Deployment(
        region=region,
        supervisor_url=url,
        supervisor_runtime_id=runtime_id,
        supervisor_endpoint=endpoint,
        cognito_client_id=_tf_output("cognito_app_client_id"),
        child_runtime_ids=_tf_output("agent_runtime_ids", as_json=True) or {},
        child_endpoints=_tf_output("agent_endpoint_names", as_json=True) or {},
    )


def _supervisor_url(region: str, runtime_arn: str, endpoint: str) -> str:
    return (
        f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/"
        f"{quote(runtime_arn, safe='')}/invocations?qualifier={endpoint}"
    )


def _named_endpoint(ac, runtime_id: str) -> str:
    """Prefer the stack's named endpoint over the implicit DEFAULT one."""
    eps = ac.list_agent_runtime_endpoints(agentRuntimeId=runtime_id).get("runtimeEndpoints", [])
    names = [e["name"] for e in eps if e.get("status") == "READY"]
    named = [n for n in names if n != "DEFAULT"]
    return (named or names or ["DEFAULT"])[0]


def discover_deployment_from_agentcore(
    runtime_prefix: str,
    region: str,
    child_names: list[str],
    *,
    ac=None,
    cognito=None,
) -> Deployment:
    """Locate a deployed stack through the AgentCore and Cognito APIs.

    For stacks whose Terraform state you cannot (or should not) read, e.g. a
    shared demo deployment. Relies on the deploy scripts' naming convention:
    supervisor ``{prefix}_runtime``, children ``{prefix}_{agent_name}_runtime``
    (hyphens → underscores), Cognito pool ``{prefix with hyphens}-user-pool``.
    ``EVAL_COGNITO_CLIENT_ID`` overrides the client lookup.
    """
    import boto3

    _load_env_file(REPO_ROOT / "scripts" / ".env")
    ac = ac or boto3.client("bedrock-agentcore-control", region_name=region)
    by_name: dict[str, dict] = {}
    token = None
    while True:
        resp = ac.list_agent_runtimes(**({"nextToken": token} if token else {}))
        for r in resp.get("agentRuntimes", []):
            by_name[r["agentRuntimeName"]] = r
        token = resp.get("nextToken")
        if not token:
            break

    sup = by_name.get(f"{runtime_prefix}_runtime")
    if not sup:
        raise RuntimeError(f"No supervisor runtime named '{runtime_prefix}_runtime' in {region}")
    sup_endpoint = _named_endpoint(ac, sup["agentRuntimeId"])

    child_ids: dict[str, str] = {}
    child_eps: dict[str, str] = {}
    for name in child_names:
        r = by_name.get(f"{runtime_prefix}_{name.replace('-', '_')}_runtime")
        if r:
            child_ids[name] = r["agentRuntimeId"]
            child_eps[name] = _named_endpoint(ac, r["agentRuntimeId"])
        else:
            logger.warning("Child runtime for '%s' not found under prefix '%s'", name, runtime_prefix)

    client_id = os.environ.get("EVAL_COGNITO_CLIENT_ID", "")
    if not client_id:
        # Only supervisor scenarios using Cognito password auth need this, so
        # a failed lookup is a warning; router (SigV4) scenarios still run.
        try:
            client_id = _cognito_client_id(cognito or boto3.client("cognito-idp", region_name=region), runtime_prefix)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cognito client lookup failed (%s); supervisor scenarios need EVAL_BEARER_TOKEN "
                           "or EVAL_COGNITO_CLIENT_ID", exc)

    return Deployment(
        region=region,
        supervisor_url=_supervisor_url(region, sup["agentRuntimeArn"], sup_endpoint),
        supervisor_runtime_id=sup["agentRuntimeId"],
        supervisor_endpoint=sup_endpoint,
        cognito_client_id=client_id,
        child_runtime_ids=child_ids,
        child_endpoints=child_eps,
    )


def _paged(call, key: str, **kwargs):
    """Yield items across NextToken pages (Cognito list APIs)."""
    token = None
    while True:
        resp = call(**kwargs, **({"NextToken": token} if token else {}))
        yield from resp.get(key, [])
        token = resp.get("NextToken")
        if not token:
            return


def _cognito_client_id(cognito, runtime_prefix: str) -> str:
    pool_name = f"{runtime_prefix.replace('_', '-')}-user-pool"
    pools = [p for p in _paged(cognito.list_user_pools, "UserPools", MaxResults=60) if p["Name"] == pool_name]
    if len(pools) != 1:
        raise RuntimeError(f"expected one Cognito pool named '{pool_name}', found {len(pools)}")
    clients = list(_paged(cognito.list_user_pool_clients, "UserPoolClients", UserPoolId=pools[0]["Id"], MaxResults=60))
    if len(clients) != 1:
        raise RuntimeError(f"expected one app client in '{pool_name}', found {len(clients)}")
    return clients[0]["ClientId"]


def supervisor_token(dep: Deployment) -> str:
    """Bearer token for the supervisor's JWT authorizer.

    ``EVAL_BEARER_TOKEN`` (an ID token obtained elsewhere, e.g. an SSO /
    federated portal sign-in) takes precedence over Cognito password auth,
    which only works for pools/clients that allow USER_PASSWORD_AUTH.
    """
    token = os.environ.get("EVAL_BEARER_TOKEN", "").strip()
    return token or cognito_token(dep)


def cognito_token(dep: Deployment) -> str:
    import boto3

    user = os.environ.get("COGNITO_USERNAME", "")
    password = os.environ.get("COGNITO_PASSWORD", "")
    if not dep.cognito_client_id:
        raise RuntimeError("no Cognito app client id (set EVAL_BEARER_TOKEN or EVAL_COGNITO_CLIENT_ID)")
    if not user or not password:
        raise RuntimeError("COGNITO_USERNAME / COGNITO_PASSWORD not set (scripts/.env)")
    resp = boto3.client("cognito-idp", region_name=dep.region).initiate_auth(
        ClientId=dep.cognito_client_id,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": user, "PASSWORD": password},
    )
    return resp["AuthenticationResult"]["IdToken"]


# ---------------------------------------------------------------------------
# Invocation
# ---------------------------------------------------------------------------


@dataclass
class LiveRun:
    session_id: str
    started_at: datetime
    finished_at: datetime
    response_text: str = ""
    sse_tool_calls: list[str] = field(default_factory=list)
    error: str | None = None


def invoke(dep: Deployment, token: str, scenario: Scenario, timeout: float = 300.0) -> LiveRun:
    """Invoke the supervisor over AG-UI with an explicit runtime session id."""
    import httpx

    session_id = f"eval-{scenario.id}-{uuid.uuid4()}"
    actor = os.environ.get("EVAL_ACTOR_ID", "agentcore-evals")
    payload = {
        "threadId": session_id,
        "runId": str(uuid.uuid4()),
        "messages": [{"id": str(uuid.uuid4()), "role": "user", "content": scenario.prompt}],
        "state": {},
        "tools": [],
        "context": [],
        "forwardedProps": {"session_id": session_id, "actor_id": actor},
    }
    run = LiveRun(session_id=session_id, started_at=datetime.now(timezone.utc), finished_at=datetime.now(timezone.utc))
    try:
        with httpx.Client(timeout=timeout) as client, client.stream(
            "POST",
            dep.supervisor_url,
            json=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                SESSION_HEADER: session_id,
            },
        ) as resp:
            if resp.status_code != 200:
                resp.read()
                run.error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                return run
            buffer = ""
            for chunk in resp.iter_bytes():
                buffer += chunk.decode("utf-8", errors="replace")
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.strip()
                    if not line.startswith("data: "):
                        continue
                    try:
                        event = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
                    etype = event.get("type", "")
                    if etype == "TEXT_MESSAGE_CONTENT":
                        run.response_text += event.get("delta", "")
                    elif etype == "TOOL_CALL_START":
                        run.sse_tool_calls.append(str(event.get("toolCallName", "")))
                    elif etype == "RUN_ERROR":
                        run.error = str(event.get("message", "RUN_ERROR"))
    except Exception as exc:  # noqa: BLE001 - recorded as an execution error
        run.error = f"{type(exc).__name__}: {exc}"
    finally:
        run.finished_at = datetime.now(timezone.utc)
    return run


def invoke_runtime(dep: Deployment, agent: str, scenario: Scenario, timeout: int = 300, client=None) -> LiveRun:
    """Invoke a non-supervisor agent runtime directly with SigV4.

    This is exactly how the supervisor delegates (``registry._delegate``), so
    it exercises the real router → worker → Gateway/MCP tool chain without
    the supervisor's user-facing JWT authorizer.
    """
    import boto3
    from botocore.config import Config

    session_id = f"eval-{scenario.id}-{uuid.uuid4()}"
    run = LiveRun(session_id=session_id, started_at=datetime.now(timezone.utc), finished_at=datetime.now(timezone.utc))
    client = client or boto3.client(
        "bedrock-agentcore", region_name=dep.region,
        config=Config(read_timeout=timeout, connect_timeout=10, retries={"max_attempts": 1}),
    )
    try:
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=dep.runtime_arn(agent),
            qualifier=dep.endpoint_for(agent),
            runtimeSessionId=session_id,
            payload=json.dumps({"prompt": scenario.prompt}).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )
        body = resp.get("response", b"")
        text = body.read().decode("utf-8") if hasattr(body, "read") else (
            body.decode("utf-8") if isinstance(body, bytes) else str(body))
        run.response_text = _response_text(text)
    except Exception as exc:  # noqa: BLE001 - recorded as an execution error
        run.error = f"{type(exc).__name__}: {exc}"
    finally:
        run.finished_at = datetime.now(timezone.utc)
    return run


def _response_text(raw: str) -> str:
    """Mirror registry._delegate: plain text, JSON dict, or double-encoded JSON."""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except (json.JSONDecodeError, TypeError):
                return parsed
        if isinstance(parsed, dict):
            return str(parsed.get("response", parsed.get("data", raw)))
    except (json.JSONDecodeError, TypeError):
        pass
    return raw


# ---------------------------------------------------------------------------
# Telemetry collection
# ---------------------------------------------------------------------------


def collect_session_spans(dep: Deployment, run: LiveRun, max_wait: int = 600, poll: int = 30,
                          agent: str = "supervisor", collector=None, sleep=time.sleep) -> list[dict]:
    """Session spans + content records for ``agent`` (aws/spans + its runtime log group).

    Runtime-log content records and ``aws/spans`` ingest independently, and
    each runtime's spans arrive in their own batches, so the SDK collector
    can return a partial session. Keep polling until an agent span is
    present, the span tree has no gaps (see ``telemetry.span_tree_problems``),
    and the item count is stable between two polls, or ``max_wait`` elapses.
    A session still incomplete at the deadline is reported blocking
    INCOMPLETE and not evaluated.
    """
    if collector is None:
        from bedrock_agentcore.evaluation import CloudWatchAgentSpanCollector

        collector = CloudWatchAgentSpanCollector(
            log_group_name=dep.log_group_for(agent),
            region=dep.region,
            max_wait_seconds=poll,
            poll_interval_seconds=min(poll, 10),
        )
    deadline = time.monotonic() + max_wait
    previous = -1
    docs: list[dict] = []
    while True:
        docs = collector.collect(
            session_id=run.session_id,
            start_time=run.started_at - timedelta(minutes=1),
            end_time=datetime.now(timezone.utc),
        ) or []
        summary = summarize(docs)
        ready = summary.agent_span_count > 0 and not summary.tree_problems
        if ready and len(docs) == previous:
            return docs
        previous = len(docs)
        if time.monotonic() >= deadline:
            return docs
        sleep(poll)


def agents_in_services(services: list[str], agent_names: list[str]) -> list[str]:
    """Hierarchy agents whose runtime emitted spans, from raw service.name values."""
    return normalize_child_services(services, agent_names)


# Spans the Evaluate API maps to content records. Model-client ``chat`` spans
# without a record are normal (each turn also has a recorded ``chat`` span).
_RECORDED_OPS = ("invoke_agent", "execute_tool")


def spans_missing_content(docs: list[dict]) -> list[str]:
    """Ids of invoke_agent/execute_tool spans that have no content record yet."""
    recorded = {d.get("spanId") for d in docs if "body" in d}
    return [
        d["spanId"] for d in docs
        if "body" not in d and "spanId" in d
        and (d.get("attributes") or {}).get("gen_ai.operation.name") in _RECORDED_OPS
        and d["spanId"] not in recorded
    ]


def collect_participant_content(dep: Deployment, run: LiveRun, docs: list[dict], entry: str,
                                agent_names: list[str], collector_factory=None, max_wait: int = 300,
                                poll: int = 20, sleep=time.sleep) -> list[dict]:
    """Add content records from every runtime that emitted spans in the session.

    The Evaluate API rejects a session (``LogEventMissingException``) when an
    agent or tool span has no matching content record, and each runtime
    writes its records to its own log group, where they can land after the
    spans. Spans already come from ``aws/spans``; only content records
    (``body``) are taken from the log groups. Polls until every
    invoke_agent/execute_tool span has a record or ``max_wait`` elapses (the
    evaluator then reports what is still missing).
    """
    services = sorted({((d.get("resource") or {}).get("attributes") or {}).get("service.name", "")
                       for d in docs if "spanId" in d and "body" not in d} - {""})
    participants = [a for a in agents_in_services(services, agent_names)
                    if a == entry or a in dep.child_runtime_ids]
    if entry not in participants:
        participants.insert(0, entry)
    if collector_factory is None:
        from bedrock_agentcore.evaluation import CloudWatchAgentSpanCollector

        def collector_factory(log_group):
            return CloudWatchAgentSpanCollector(log_group_name=log_group, region=dep.region,
                                                max_wait_seconds=10, poll_interval_seconds=5)
    seen = {json.dumps(d, sort_keys=True, default=str) for d in docs}
    merged = list(docs)
    deadline = time.monotonic() + max_wait
    while True:
        for agent in participants:
            if agent != "supervisor" and agent not in dep.child_runtime_ids:
                continue
            extra = collector_factory(dep.log_group_for(agent)).collect(
                session_id=run.session_id,
                start_time=run.started_at - timedelta(minutes=1),
                end_time=datetime.now(timezone.utc),
            ) or []
            for d in extra:
                key = json.dumps(d, sort_keys=True, default=str)
                if "body" in d and key not in seen:
                    seen.add(key)
                    merged.append(d)
        missing = spans_missing_content(merged)
        if not missing or time.monotonic() >= deadline:
            break
        logger.info("  %d span(s) still without content records; waiting…", len(missing))
        sleep(poll)
    logger.info("  content records from %s (%d → %d items, %d span(s) unmatched)",
                ", ".join(participants), len(docs), len(merged), len(spans_missing_content(merged)))
    return merged


def _insights(logs, log_group: str, query: str, start: datetime, end: datetime, wait: int = 60) -> list[dict]:
    qid = logs.start_query(
        logGroupName=log_group,
        startTime=int(start.timestamp()),
        endTime=int(end.timestamp()),
        queryString=query,
        limit=1000,
    )["queryId"]
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        res = logs.get_query_results(queryId=qid)
        if res["status"] == "Complete":
            return [{f["field"]: f["value"] for f in row} for row in res.get("results", [])]
        if res["status"] in ("Failed", "Cancelled", "Timeout"):
            raise RuntimeError(f"Logs Insights query {res['status'].lower()}")
        time.sleep(2)
    raise TimeoutError(f"Logs Insights query did not complete within {wait}s")


def child_services_in_traces(dep: Deployment, trace_ids: list[str], run: LiveRun) -> tuple[list[str], str | None]:
    """service.name values seen in aws/spans for the supervisor's trace(s).

    If trace context propagates across ``InvokeAgentRuntime``, child runtime
    spans share the supervisor's trace id and show up here. If it does not,
    coverage is reported INCOMPLETE rather than silently evaluating only the
    supervisor.

    Returns ``(services, error)``; ``error`` is set when the lookup itself
    failed, so callers can tell "not in the trace" from "could not check".
    """
    if not trace_ids:
        return [], None
    import boto3

    logs = boto3.client("logs", region_name=dep.region)
    quoted = ", ".join(f'"{t}"' for t in trace_ids[:50])
    query = (
        f"filter traceId in [{quoted}]"
        "\n| stats count(*) as n by resource.attributes.service.name as svc"
    )
    try:
        rows = _insights(
            logs, AWS_SPANS_LOG_GROUP, query,
            run.started_at - timedelta(minutes=1), run.finished_at + timedelta(minutes=10),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Child-trace lookup failed: %s", exc)
        return [], f"{type(exc).__name__}: {exc}"
    return [r.get("svc", "") for r in rows if r.get("svc")], None


def _hierarchy_agent_names() -> list[str]:
    path = REPO_ROOT / "src" / "agents" / "hierarchy.json"
    try:
        return list(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return []


def service_agent(service: str, agent_names: list[str]) -> str | None:
    """Hierarchy agent that emitted spans under ``service`` (or None).

    Runtimes without OTEL_SERVICE_NAME report ``<prefix>_<agent>_runtime.<endpoint>``
    (hyphens become underscores). Agent names can be suffixes of each other
    (``governance-agent`` / ``tag-governance-agent``), so every candidate
    from the full hierarchy is considered and the longest match wins.
    """
    name = service.lower().split(".", 1)[0].replace("-", "_")
    candidates = list(dict.fromkeys([*agent_names, *_hierarchy_agent_names()]))
    best = None
    for agent in candidates:
        a = agent.lower().replace("-", "_")
        if name == a or name.endswith(f"_{a}_runtime") or name == f"{a}_runtime":
            if best is None or len(a) > len(best.replace("-", "_")):
                best = agent
    return best


def normalize_child_services(services: list[str], child_names: list[str]) -> list[str]:
    """Map raw service.name values back to the given hierarchy agent names."""
    found = {service_agent(s, child_names) for s in services}
    return [name for name in child_names if name in found]
