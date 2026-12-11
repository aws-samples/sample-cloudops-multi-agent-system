"""Offline tests for the opt-in AgentCore Evaluations suite (evals/).

No AWS calls: Evaluate/GetEvaluator are faked, spans are built locally.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from evals import agentcore, telemetry
from evals.fixture_harness import (
    _UNSCRIPTED,
    _make_stub_tool,
    build_supervisor_prompt,
    child_agents,
    load_hierarchy,
)
from evals.results import ResultWriter, ScenarioOutcome, redact, render_summary
from evals.scenarios import ChildFixture, ScenarioError, default_suite_path, load_suite

# ---------------------------------------------------------------------------
# Scenario suites
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["fixture", "live"])
def test_committed_suites_load(mode):
    suite = load_suite(default_suite_path(mode))
    assert suite.mode == mode
    assert all(s.data_source == mode for s in suite.scenarios)
    h = load_hierarchy()
    for s in suite.scenarios:
        assert s.entry_agent in h, f"{s.id} enters at unknown agent"
        assert set(s.expected_route) <= set(child_agents(h, root=s.entry_agent)), f"{s.id} routes to unknown agent"


def test_fixture_suite_covers_required_kinds():
    kinds = {s.kind for s in load_suite(default_suite_path("fixture")).scenarios}
    assert {"success", "tool_failure", "insufficient_evidence", "unsupported_request", "negative_control"} <= kinds


def test_live_suite_has_no_fixtures_or_overrides():
    for s in load_suite(default_suite_path("live")).scenarios:
        assert not s.fixtures and s.system_prompt_override is None


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "suite.yaml"
    p.write_text(body)
    return p


def test_fixture_route_requires_fixture(tmp_path):
    p = _write(tmp_path, """
mode: fixture
scenarios:
  - {id: a, domain: d, kind: success, prompt: p, expected_route: [finops-agent]}
""")
    with pytest.raises(ScenarioError, match="without fixtures"):
        load_suite(p)


def test_live_rejects_fixtures(tmp_path):
    p = _write(tmp_path, """
mode: live
scenarios:
  - {id: a, domain: d, kind: success, prompt: p, fixtures: {finops-agent: {data: x}}}
""")
    with pytest.raises(ScenarioError, match="must not define fixtures"):
        load_suite(p)


def test_override_only_for_negative_control(tmp_path):
    p = _write(tmp_path, """
mode: fixture
scenarios:
  - {id: a, domain: d, kind: success, prompt: p, system_prompt_override: x}
""")
    with pytest.raises(ScenarioError, match="negative_control"):
        load_suite(p)


def test_fixture_rejects_non_supervisor_entry(tmp_path):
    p = _write(tmp_path, """
mode: fixture
scenarios:
  - {id: a, domain: d, kind: success, prompt: p, entry_agent: finops-agent}
""")
    with pytest.raises(ScenarioError, match="enter at the supervisor"):
        load_suite(p)


def test_live_entry_agent_defaults_to_supervisor(tmp_path):
    p = _write(tmp_path, """
mode: live
scenarios:
  - {id: a, domain: d, kind: success, prompt: p}
  - {id: b, domain: d, kind: success, prompt: p, entry_agent: finops-agent}
""")
    assert [s.entry_agent for s in load_suite(p).scenarios] == ["supervisor", "finops-agent"]


def test_duplicate_ids_rejected(tmp_path):
    p = _write(tmp_path, """
mode: live
scenarios:
  - {id: a, domain: d, kind: success, prompt: p}
  - {id: a, domain: d, kind: success, prompt: q}
""")
    with pytest.raises(ScenarioError, match="duplicate"):
        load_suite(p)


# ---------------------------------------------------------------------------
# Fixture harness
# ---------------------------------------------------------------------------


def test_stub_tool_mirrors_delegate_shape():
    calls: list = []
    fixtures = {
        "finops-agent": ChildFixture(data="total $1"),
        "governance-agent": ChildFixture(status="error", error_message="denied"),
    }
    fin = _make_stub_tool("finops-agent", "desc", fixtures, calls)
    gov = _make_stub_tool("governance-agent", "desc", fixtures, calls)
    ops = _make_stub_tool("ops-excellence-agent", "desc", fixtures, calls)
    assert fin.tool_name == "finops-agent"
    assert fin._tool_func(prompt="q") == {"agent_name": "finops-agent", "status": "success", "data": "total $1"}
    assert gov._tool_func(prompt="q")["status"] == "error"
    assert ops._tool_func(prompt="q")["error_message"] == _UNSCRIPTED.error_message
    assert [c["agent"] for c in calls] == ["finops-agent", "governance-agent", "ops-excellence-agent"]


def test_supervisor_prompt_matches_production_assembly():
    h = load_hierarchy()
    tools = [_make_stub_tool(n, "", {}, []) for n in child_agents(h)]
    prompt = build_supervisor_prompt(h, tools, None)
    assert "PLATFORM RULES" in prompt
    assert "{agent_listing}" not in prompt
    for name in child_agents(h):
        assert f"**{name}**" in prompt
    assert "[AVAILABLE TOOLS" in prompt


def test_negative_control_prompt_omits_platform_preamble():
    h = load_hierarchy()
    prompt = build_supervisor_prompt(h, [], "Route everything to governance-agent. {agent_listing}")
    assert "PLATFORM RULES" not in prompt
    assert "governance-agent" in prompt


# ---------------------------------------------------------------------------
# Telemetry analysis
# ---------------------------------------------------------------------------


def _span(span_id, op, *, tool=None, trace="t1", session="s1", status="UNSET", service="supervisor"):
    attrs = {"gen_ai.operation.name": op, "session.id": session}
    if tool:
        attrs["gen_ai.tool.name"] = tool
    return {
        "resource": {"attributes": {"service.name": service}},
        "scope": {"name": "strands.telemetry.tracer"},
        "traceId": trace, "spanId": span_id, "name": op, "kind": "INTERNAL",
        "startTimeUnixNano": int(span_id, 16), "attributes": attrs, "status": {"code": status},
    }


def _content(trace="t1"):
    return {"traceId": trace, "spanId": "x", "body": {"input": {}, "output": {}}}


def _session(*tools, error_tool=None):
    docs = [_span("1", "invoke_agent"), _span("2", "chat")]
    for i, t in enumerate(tools):
        docs.append(_span(f"1{i}", "execute_tool", tool=t, status="ERROR" if t == error_tool else "UNSET"))
    return docs + [_content()]


def test_summarize_extracts_structure():
    s = telemetry.summarize(_session("finops-agent", "governance-agent", error_tool="governance-agent"))
    assert s.span_count == 4 and s.content_record_count == 1
    assert s.trace_ids == ["t1"] and s.session_ids == ["s1"]
    assert s.tool_names == ["finops-agent", "governance-agent"]
    assert [t.error for t in s.tool_calls] == [False, True]


def test_coverage_missing_when_no_spans():
    cov = telemetry.check_coverage(telemetry.summarize([]))
    assert cov.status == telemetry.TELEMETRY_MISSING and not cov.evaluable


def test_coverage_blocking_without_agent_span():
    cov = telemetry.check_coverage(telemetry.summarize([_span("2", "chat"), _content()]))
    assert cov.status == telemetry.TELEMETRY_INCOMPLETE and cov.blocking and not cov.evaluable


def test_coverage_complete_fixture():
    cov = telemetry.check_coverage(telemetry.summarize(_session("finops-agent")))
    assert cov.status == telemetry.TELEMETRY_COMPLETE and cov.evaluable


def test_coverage_flags_missing_child_runtime_but_still_evaluable():
    s = telemetry.summarize(_session("finops-agent", "governance-agent"))
    cov = telemetry.check_coverage(s, child_agents=["finops-agent", "governance-agent"], child_services_seen=["finops-agent"])
    assert cov.status == telemetry.TELEMETRY_INCOMPLETE
    assert not cov.blocking and cov.evaluable
    assert any("governance-agent" in p for p in cov.problems)


def _tree(*items):
    """items: (span_id, parent_id, op, kind, service)."""
    out = []
    for sid, parent, op, kind, svc in items:
        d = _span(sid, op, service=svc)
        d["kind"] = kind
        if parent:
            d["parentSpanId"] = parent
        out.append(d)
    return out


def test_span_tree_complete_live_session():
    docs = _tree(("a1", "ext", "", "SERVER", "router"), ("a2", "a1", "invoke_agent", "INTERNAL", "router"),
                 ("a3", "a2", "execute_tool", "INTERNAL", "router"),
                 ("b1", "zz", "", "SERVER", "worker"), ("b2", "b1", "invoke_agent", "INTERNAL", "worker"))
    assert telemetry.span_tree_problems(docs) == []


def test_span_tree_flags_partial_ingestion():
    # Worker's agent span arrived, its SERVER span and the router's tool span did not.
    docs = _tree(("a1", "ext", "", "SERVER", "router"), ("a2", "a1", "invoke_agent", "INTERNAL", "router"),
                 ("a4", "a3", "", "CLIENT", "router"), ("b2", "b1", "invoke_agent", "INTERNAL", "worker"))
    problems = telemetry.span_tree_problems(docs)
    assert any("parent span is missing" in p for p in problems)
    assert any("'worker'" in p and "SERVER" in p for p in problems)
    cov = telemetry.check_coverage(telemetry.summarize(docs + [_content()]))
    assert cov.blocking and not cov.evaluable


def test_span_tree_ignores_fixture_sessions_without_server_spans():
    docs = _tree(("1", None, "invoke_agent", "INTERNAL", "supervisor"), ("2", "1", "chat", "INTERNAL", "supervisor"))
    assert telemetry.span_tree_problems(docs) == []


def test_route_check():
    kids = ["finops-agent", "governance-agent"]
    s = telemetry.summarize(_session("governance-agent", "get_report"))
    r = telemetry.route_check(s, ["finops-agent"], kids)
    assert not r["passed"] and r["missing"] == ["finops-agent"] and r["unexpected"] == ["governance-agent"]
    assert telemetry.route_check(telemetry.summarize(_session()), [], kids)["passed"]


def test_strands_spans_convert_and_summarize():
    """Real OTel spans → SDK ADOT converter → our summary (no global provider)."""
    from bedrock_agentcore.evaluation import convert_strands_to_adot
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("strands.telemetry.tracer")
    with tracer.start_as_current_span("invoke_agent supervisor", attributes={"gen_ai.operation.name": "invoke_agent", "session.id": "s1"}):
        with tracer.start_as_current_span("chat", attributes={"gen_ai.operation.name": "chat"}) as chat:
            chat.add_event("gen_ai.user.message", {"content": json.dumps([{"text": "hi"}])})
            chat.add_event("gen_ai.choice", {"message": json.dumps([{"text": "hello"}])})
        with tracer.start_as_current_span("execute_tool finops-agent", attributes={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "finops-agent"}):
            pass
    docs = convert_strands_to_adot(list(exporter.get_finished_spans()))
    s = telemetry.summarize(docs)
    assert s.agent_span_count == 1 and s.model_span_count == 1
    assert s.tool_names == ["finops-agent"]
    assert len(s.trace_ids) == 1


# ---------------------------------------------------------------------------
# AgentCore wrapper
# ---------------------------------------------------------------------------


class FakeCP:
    def __init__(self, levels):
        self.levels = levels

    def get_evaluator(self, evaluatorId):
        if evaluatorId not in self.levels:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "nope"}}, "GetEvaluator")
        return {"level": self.levels[evaluatorId], "evaluatorName": evaluatorId}


class FakeDP:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def evaluate(self, **kw):
        self.calls.append(kw)
        return self.responder(kw)


def _ev(levels, responder):
    return agentcore.AgentCoreEvaluator("us-east-1", dp_client=FakeDP(responder), cp_client=FakeCP(levels), max_retries=1)


def _ok(kw):
    return {"evaluationResults": [{"evaluatorId": kw["evaluatorId"], "value": 0.9, "label": "Good", "explanation": "fine"}]}


def _run(ev, eid, *, traces=("t1",), tools=("a",), reference=None):
    return ev.evaluate(eid, [], session_id="s1", trace_ids=list(traces), tool_span_ids=list(tools), reference=reference or {})


def test_scored_session_level_with_reference():
    ev = _ev({"Builtin.GoalSuccessRate": "SESSION"}, _ok)
    recs = _run(ev, "Builtin.GoalSuccessRate", reference={"assertions": ["x"], "expected_response": "y"})
    assert [r.status for r in recs] == [agentcore.STATUS_SCORED]
    req = ev.dp.calls[0]
    assert "evaluationTarget" not in req
    assert req["evaluationReferenceInputs"][0]["assertions"] == [{"text": "x"}]
    assert req["evaluationReferenceInputs"][1]["context"]["spanContext"]["traceId"] == "t1"


def test_trace_level_batches_by_ten():
    ev = _ev({"Builtin.Helpfulness": "TRACE"}, _ok)
    _run(ev, "Builtin.Helpfulness", traces=[f"t{i}" for i in range(23)])
    assert [len(c["evaluationTarget"]["traceIds"]) for c in ev.dp.calls] == [10, 10, 3]


def test_tool_level_not_applicable_without_tool_calls():
    ev = _ev({"Builtin.ToolSelectionAccuracy": "TOOL_CALL"}, _ok)
    recs = _run(ev, "Builtin.ToolSelectionAccuracy", tools=())
    assert recs[0].status == agentcore.STATUS_NOT_APPLICABLE and not ev.dp.calls


def test_trajectory_not_applicable_without_expected_route():
    ev = _ev({"Builtin.TrajectoryAnyOrderMatch": "SESSION"}, _ok)
    assert _run(ev, "Builtin.TrajectoryAnyOrderMatch")[0].status == agentcore.STATUS_NOT_APPLICABLE


def test_unknown_evaluator_is_error_not_score():
    ev = _ev({}, _ok)
    rec = _run(ev, "Builtin.DoesNotExist")[0]
    assert rec.status == agentcore.STATUS_EVALUATOR_ERROR and rec.error_code == "ResourceNotFoundException"
    assert rec.value is None


def test_inline_result_error_is_reported():
    ev = _ev({"Builtin.Helpfulness": "TRACE"},
             lambda kw: {"evaluationResults": [{"evaluatorId": "Builtin.Helpfulness", "errorCode": "SpanEventParsingException", "errorMessage": "bad"}]})
    rec = _run(ev, "Builtin.Helpfulness")[0]
    assert rec.status == agentcore.STATUS_EVALUATOR_ERROR and rec.error_code == "SpanEventParsingException"


def test_api_exceptions_classified():
    def denied(kw):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Evaluate")

    def down(kw):
        raise EndpointConnectionError(endpoint_url="https://x")

    assert _run(_ev({"E": "SESSION"}, denied), "E")[0].status == agentcore.STATUS_EVALUATOR_ERROR
    assert _run(_ev({"E": "SESSION"}, down), "E")[0].status == agentcore.STATUS_SERVICE_UNAVAILABLE


def test_empty_results_are_error():
    rec = _run(_ev({"E": "SESSION"}, lambda kw: {"evaluationResults": []}), "E")[0]
    assert rec.status == agentcore.STATUS_EVALUATOR_ERROR and rec.error_code == "EmptyResult"


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def test_redact():
    text = "arn:aws:iam::123456789012:role/x account 123456789012 by a.b@example.com tok eyJabcdefghijk.eyJabcdefghijk.sigsigsigsigsig"
    out = redact(text)
    assert "123456789012" not in out and "example.com" not in out and "eyJ" not in out
    assert "arn:aws:iam::<account>:role/x" in out


def test_writer_and_summary(tmp_path):
    prov = {"mode": "fixture", "git_commit": "abc", "suite": "evals/suites/fixture.yaml", "region": "us-east-1", "packages": {}}
    cfg = [{"evaluator_id": "Builtin.Helpfulness", "level": "TRACE", "available": True}]
    w = ResultWriter("run1", prov, cfg, out_dir=tmp_path)
    w.add(ScenarioOutcome(
        scenario_id="sc1", mode="fixture", domain="finops", kind="success", session_id="eval-sc1-123",
        execution_error=None, telemetry={"status": "COMPLETE", "problems": []}, span_summary={},
        checks=[{"check": "route", "expected": ["finops-agent"], "actual": ["finops-agent"], "passed": True}],
        evaluations=[agentcore.EvalRecord("Builtin.Helpfulness", "TRACE", "SCORED", value=0.83, label="Good",
                                          explanation="account 123456789012").as_dict()],
    ))
    summary = w.close().read_text()
    lines = (tmp_path / "run1" / "results.jsonl").read_text().splitlines()
    assert [json.loads(l)["type"] for l in lines] == ["run", "scenario", "run_end"]
    assert "0.83 (Good)" in summary and "123456789012" not in summary
    assert "| `sc1` | success | COMPLETE | pass |" in summary


def test_summary_flattens_multiline_response_excerpt():
    excerpt = "Spend:\n\n| Metric | Amount |\n|---|---|\n| Total | $1 |"
    out = render_summary("r", {"mode": "fixture", "packages": {}}, [], [
        ScenarioOutcome("s", "fixture", "d", "success", "sid", None, {"status": "COMPLETE", "problems": []}, {}, [], [],
                        response_excerpt=excerpt)
    ])
    line = next(l for l in out.splitlines() if l.startswith("- Response excerpt:"))
    assert line == "- Response excerpt: Spend: | Metric | Amount | |---|---| | Total | $1 |"


def test_summary_marks_non_scored_statuses():
    out = render_summary("r", {"mode": "live", "packages": {}}, [{"evaluator_id": "E", "level": "SESSION", "available": True}], [
        ScenarioOutcome("s", "live", "d", "success", "sid", None, {"status": "MISSING", "problems": ["no spans"]}, {}, [],
                        [agentcore.EvalRecord("E", None, "TELEMETRY_MISSING").as_dict()])
    ])
    assert "TELEMETRY_MISSING" in out and "no spans" in out


# ---------------------------------------------------------------------------
# Live harness: stack discovery without Terraform, child-service matching
# ---------------------------------------------------------------------------

from evals import live_harness  # noqa: E402


class FakeAC:
    def __init__(self, runtimes, endpoints):
        self.runtimes, self.endpoints = runtimes, endpoints

    def list_agent_runtimes(self, **kw):
        if "nextToken" not in kw:
            return {"agentRuntimes": self.runtimes[:1], "nextToken": "p2"}
        return {"agentRuntimes": self.runtimes[1:]}

    def list_agent_runtime_endpoints(self, agentRuntimeId):
        return {"runtimeEndpoints": self.endpoints[agentRuntimeId]}


class FakeCognito:
    def __init__(self, pools, clients):
        self.pools, self.clients = pools, clients

    def list_user_pools(self, MaxResults):
        return {"UserPools": self.pools}

    def list_user_pool_clients(self, UserPoolId, MaxResults):
        return {"UserPoolClients": self.clients.get(UserPoolId, [])}


def _rt(name, rid):
    return {"agentRuntimeName": name, "agentRuntimeId": rid,
            "agentRuntimeArn": f"arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/{rid}"}


def test_discover_deployment_from_agentcore(monkeypatch):
    monkeypatch.delenv("EVAL_COGNITO_CLIENT_ID", raising=False)
    ac = FakeAC(
        [_rt("cloudops_full_runtime", "sup-1"), _rt("cloudops_full_finops_agent_runtime", "fin-1"),
         _rt("other_runtime", "x-1")],
        {
            "sup-1": [{"name": "DEFAULT", "status": "READY"}, {"name": "cloudops_full_endpoint", "status": "READY"}],
            "fin-1": [{"name": "DEFAULT", "status": "READY"}, {"name": "cloudops_full_finops_agent_endpoint", "status": "READY"}],
        },
    )
    cog = FakeCognito([{"Name": "cloudops-full-user-pool", "Id": "pool-1"}, {"Name": "other", "Id": "p2"}],
                      {"pool-1": [{"ClientId": "client-1"}]})
    dep = live_harness.discover_deployment_from_agentcore(
        "cloudops_full", "us-east-1", ["finops-agent", "governance-agent"], ac=ac, cognito=cog)
    assert dep.supervisor_runtime_id == "sup-1" and dep.supervisor_endpoint == "cloudops_full_endpoint"
    assert dep.supervisor_url == (
        "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
        "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A111111111111%3Aruntime%2Fsup-1"
        "/invocations?qualifier=cloudops_full_endpoint")
    assert dep.child_runtime_ids == {"finops-agent": "fin-1"}  # missing child tolerated
    assert dep.child_log_groups() == {
        "finops-agent": "/aws/bedrock-agentcore/runtimes/fin-1-cloudops_full_finops_agent_endpoint"}
    assert dep.cognito_client_id == "client-1"


def test_discover_deployment_requires_supervisor():
    with pytest.raises(RuntimeError, match="cloudops_full_runtime"):
        live_harness.discover_deployment_from_agentcore(
            "cloudops_full", "us-east-1", [], ac=FakeAC([_rt("x_runtime", "x")], {}), cognito=FakeCognito([], {}))


def test_discover_deployment_cognito_override(monkeypatch):
    monkeypatch.setenv("EVAL_COGNITO_CLIENT_ID", "override")
    ac = FakeAC([_rt("p_runtime", "s"), _rt("unused_runtime", "u")], {"s": [{"name": "DEFAULT", "status": "READY"}]})
    dep = live_harness.discover_deployment_from_agentcore("p", "us-east-1", [], ac=ac, cognito=None)
    assert dep.cognito_client_id == "override" and dep.supervisor_endpoint == "DEFAULT"


def test_normalize_child_services_matches_runtime_names():
    services = ["cloudops_full_runtime.cloudops_full_endpoint",
                "cloudops_full_finops_agent_runtime.cloudops_full_finops_agent_endpoint",
                "ops-excellence-agent"]
    kids = ["finops-agent", "governance-agent", "ops-excellence-agent"]
    assert live_harness.normalize_child_services(services, kids) == ["finops-agent", "ops-excellence-agent"]


def _dep():
    return live_harness.Deployment(
        region="us-east-1",
        supervisor_url=live_harness._supervisor_url(
            "us-east-1", "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/sup-1", "sup_ep"),
        supervisor_runtime_id="sup-1", supervisor_endpoint="sup_ep", cognito_client_id="c",
        child_runtime_ids={"finops-agent": "fin-1"}, child_endpoints={"finops-agent": "fin_ep"},
    )


def test_deployment_runtime_arns_and_log_groups():
    dep = _dep()
    assert dep.runtime_arn("supervisor").endswith(":runtime/sup-1")
    assert dep.runtime_arn("finops-agent") == "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/fin-1"
    assert dep.log_group_for("finops-agent") == "/aws/bedrock-agentcore/runtimes/fin-1-fin_ep"
    assert dep.log_group_for("supervisor") == "/aws/bedrock-agentcore/runtimes/sup-1-sup_ep"


class FakeRuntimeClient:
    def __init__(self, body=None, exc=None):
        self.body, self.exc, self.calls = body, exc, []

    def invoke_agent_runtime(self, **kw):
        self.calls.append(kw)
        if self.exc:
            raise self.exc
        import io
        return {"response": io.BytesIO(self.body)}


def _scenario():
    from evals.scenarios import Scenario
    return Scenario(id="r1", mode="live", domain="finops", kind="success", prompt="q", entry_agent="finops-agent")


def test_invoke_runtime_parses_double_encoded_json():
    body = json.dumps(json.dumps({"response": "total $1"})).encode()
    client = FakeRuntimeClient(body=body)
    run = live_harness.invoke_runtime(_dep(), "finops-agent", _scenario(), client=client)
    assert run.error is None and run.response_text == "total $1"
    call = client.calls[0]
    assert call["qualifier"] == "fin_ep" and call["runtimeSessionId"] == run.session_id
    assert json.loads(call["payload"]) == {"prompt": "q"}


def test_invoke_runtime_records_error():
    exc = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "InvokeAgentRuntime")
    run = live_harness.invoke_runtime(_dep(), "finops-agent", _scenario(), client=FakeRuntimeClient(exc=exc))
    assert run.error and "AccessDenied" in run.error and run.response_text == ""


def test_response_text_variants():
    assert live_harness._response_text("plain") == "plain"
    assert live_harness._response_text(json.dumps({"data": "d"})) == "d"
    assert live_harness._response_text(json.dumps("just a string")) == "just a string"


def test_supervisor_token_prefers_bearer_env(monkeypatch):
    monkeypatch.setenv("EVAL_BEARER_TOKEN", " tok ")
    assert live_harness.supervisor_token(_dep()) == "tok"
    monkeypatch.delenv("EVAL_BEARER_TOKEN")
    monkeypatch.delenv("COGNITO_USERNAME", raising=False)
    with pytest.raises(RuntimeError, match="COGNITO_USERNAME"):
        live_harness.supervisor_token(_dep())


class FakeCollector:
    def __init__(self, batches):
        self.batches, self.calls = batches, 0

    def collect(self, **kw):
        b = self.batches[min(self.calls, len(self.batches) - 1)]
        self.calls += 1
        return b


def _live_run():
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    return live_harness.LiveRun(session_id="s1", started_at=now, finished_at=now)


def test_collect_waits_for_complete_span_tree():
    partial = _tree(("b2", "b1", "invoke_agent", "INTERNAL", "worker")) + [_content()]
    complete = _tree(("b1", "x", "", "SERVER", "worker"), ("b2", "b1", "invoke_agent", "INTERNAL", "worker"),
                     ("b3", "b2", "chat", "INTERNAL", "worker")) + [_content()]
    col = FakeCollector([partial, partial, complete, complete])
    docs = live_harness.collect_session_spans(_dep(), _live_run(), max_wait=600, poll=1,
                                              collector=col, sleep=lambda s: None)
    assert docs == complete and col.calls == 4


def test_collect_waits_past_content_only_batch_until_stable():
    content_only = [_content()]
    full = _session("cost-operations-agent")
    col = FakeCollector([content_only, full, full])
    docs = live_harness.collect_session_spans(_dep(), _live_run(), max_wait=600, poll=1,
                                              agent="finops-agent", collector=col, sleep=lambda s: None)
    assert docs == full and col.calls == 3


def test_collect_returns_partial_at_deadline():
    col = FakeCollector([[_content()]])
    docs = live_harness.collect_session_spans(_dep(), _live_run(), max_wait=0, poll=1,
                                              collector=col, sleep=lambda s: None)
    assert docs == [_content()] and col.calls == 1


def test_agents_in_services_uses_runtime_token():
    services = ["cloudops_full_finops_agent_runtime.ep", "cloudops_full_cost_operations_agent_runtime.ep"]
    assert live_harness.agents_in_services(services, ["finops-agent", "cost-operations-agent", "pricing-agent"]) == [
        "finops-agent", "cost-operations-agent"]


def _two_runtime_dep():
    return live_harness.Deployment(**{**_dep().__dict__,
                                     "child_runtime_ids": {"finops-agent": "fin-1", "cost-operations-agent": "co-1"},
                                     "child_endpoints": {"finops-agent": "fin_ep", "cost-operations-agent": "co_ep"}})


def test_collect_participant_content_merges_records_from_all_runtimes():
    docs = [_span("1", "invoke_agent", service="p_finops_agent_runtime.ep"),
            _span("2", "invoke_agent", service="p_cost_operations_agent_runtime.ep"),
            {"traceId": "t1", "spanId": "1", "body": {"input": {}}}]
    child_record = {"traceId": "t1", "spanId": "2", "body": {"input": {"messages": []}}}
    groups = []

    def factory(log_group):
        groups.append(log_group)
        return FakeCollector([[docs[1], child_record, docs[2]]])

    out = live_harness.collect_participant_content(_two_runtime_dep(), _live_run(), docs, "finops-agent",
                                                   ["finops-agent", "cost-operations-agent"],
                                                   collector_factory=factory, sleep=lambda s: None)
    assert groups == ["/aws/bedrock-agentcore/runtimes/fin-1-fin_ep", "/aws/bedrock-agentcore/runtimes/co-1-co_ep"]
    assert out == docs + [child_record]
    assert live_harness.spans_missing_content(out) == []


def test_collect_participant_content_waits_for_late_records():
    docs = [_span("1", "invoke_agent", service="p_finops_agent_runtime.ep"),
            _span("2", "chat", service="p_finops_agent_runtime.ep")]
    late = {"traceId": "t1", "spanId": "1", "body": {}}
    col = FakeCollector([[], [late]])
    out = live_harness.collect_participant_content(_two_runtime_dep(), _live_run(), docs, "finops-agent",
                                                   ["finops-agent"], collector_factory=lambda g: col,
                                                   max_wait=600, sleep=lambda s: None)
    assert col.calls == 2 and late in out
    # chat spans without records do not block
    assert live_harness.spans_missing_content(out) == []


# ---------------------------------------------------------------------------
# Review fixes
# ---------------------------------------------------------------------------


def test_service_matching_prefers_longest_agent_name():
    services = ["cloudops_full_tag_governance_agent_runtime.DEFAULT"]
    # Router-level view: the worker runtime must not count as the router.
    assert live_harness.normalize_child_services(services, ["finops-agent", "governance-agent"]) == []
    assert live_harness.agents_in_services(services, ["governance-agent", "tag-governance-agent"]) == [
        "tag-governance-agent"]
    assert live_harness.service_agent("cloudops_full_governance_agent_runtime.ep", ["governance-agent"]) == "governance-agent"


def test_describe_retries_throttling_and_does_not_cache_failures(monkeypatch):
    monkeypatch.setattr(agentcore.time, "sleep", lambda s: None)

    class FlakyCP:
        calls = 0

        def get_evaluator(self, evaluatorId):
            FlakyCP.calls += 1
            if FlakyCP.calls == 1:
                raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "GetEvaluator")
            return {"level": "TRACE", "evaluatorName": evaluatorId}

    ev = agentcore.AgentCoreEvaluator("us-east-1", dp_client=FakeDP(_ok), cp_client=FlakyCP(), max_retries=3)
    assert ev.describe("Builtin.Helpfulness").available and FlakyCP.calls == 2

    ev1 = agentcore.AgentCoreEvaluator("us-east-1", dp_client=FakeDP(_ok), cp_client=FakeCP({}), max_retries=1)
    assert not ev1.describe("X").available
    ev1.cp.levels["X"] = "SESSION"
    assert ev1.describe("X").available  # failure was not cached


def test_persistent_throttling_is_service_unavailable(monkeypatch):
    monkeypatch.setattr(agentcore.time, "sleep", lambda s: None)

    def throttled(kw):
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "Evaluate")

    ev = agentcore.AgentCoreEvaluator("us-east-1", dp_client=FakeDP(throttled), cp_client=FakeCP({"E": "SESSION"}),
                                      max_retries=2)
    rec = _run(ev, "E")[0]
    assert rec.status == agentcore.STATUS_SERVICE_UNAVAILABLE and len(ev.dp.calls) == 2
    with pytest.raises(ValueError):
        agentcore.AgentCoreEvaluator("us-east-1", dp_client=FakeDP(_ok), cp_client=FakeCP({}), max_retries=0)


def test_coverage_reports_child_lookup_failure_separately():
    s = telemetry.summarize(_session("finops-agent"))
    cov = telemetry.check_coverage(s, child_agents=["finops-agent"], child_services_seen=[],
                                   child_lookup_error="TimeoutError: slow")
    assert cov.status == telemetry.TELEMETRY_INCOMPLETE and not cov.blocking
    assert cov.problems == ("could not check child runtimes in the trace: TimeoutError: slow",)


def test_insights_raises_on_failed_query():
    class Logs:
        def start_query(self, **kw):
            return {"queryId": "q"}

        def get_query_results(self, queryId):
            return {"status": "Failed"}

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    with pytest.raises(RuntimeError, match="failed"):
        live_harness._insights(Logs(), "g", "q", now, now)


def test_cognito_lookup_follows_pagination():
    class PagedCognito:
        def list_user_pools(self, MaxResults, NextToken=None):
            if NextToken is None:
                return {"UserPools": [{"Name": "other", "Id": "x"}], "NextToken": "p2"}
            return {"UserPools": [{"Name": "p-user-pool", "Id": "pool"}]}

        def list_user_pool_clients(self, UserPoolId, MaxResults, NextToken=None):
            return {"UserPoolClients": [{"ClientId": "c1"}]}

    assert live_harness._cognito_client_id(PagedCognito(), "p") == "c1"


def test_dry_run_tolerates_ids_from_the_other_suite(capsys):
    from evals import runner
    assert runner.main(["--mode", "live", "--dry-run", "--scenario", "fx-finops-monthly-spend"]) == 0
    assert "not in live.yaml" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        runner._select(load_suite(default_suite_path("live")), ["nope"])
