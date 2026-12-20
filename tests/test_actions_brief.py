"""Financial boundaries and data flow for the opt-in Actions brief."""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from scripts import actions_brief as brief

STAMP = datetime(2026, 12, 21, 9, 20, tzinfo=brief.BEIJING)
FIVE = "000001,000002,000003,000004,000005"


@pytest.fixture
def deploy(monkeypatch):
    env = dict(GITHUB_RUN_ID="2", GITHUB_EVENT_NAME="schedule", GITHUB_REF="refs/heads/main",
               GITHUB_REPOSITORY="test/repo", GH_TOKEN="fake", GITHUB_RUN_ATTEMPT="1",
               OPENAI_API_KEY="fake", LITELLM_MODEL="openai/gpt-6.3-astra", STOCK_LIST=FIVE,
               BRIEF_FROM="2026-12-21", BRIEF_MODE="full", BRIEF_FORCE="false", BRIEF_CODES="",
               MARKET_REVIEW_ENABLED="true", TRADING_DAY_CHECK_ENABLED="true")
    runs = [dict(id=i, event="schedule", created_at="2026-12-21T01:20:00Z") for i in (1, 2)]
    calls = []

    def get(url, **kwargs):
        assert kwargs["params"]["created"] == ">=2026-12-20T16:00:00Z"
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: dict(workflow_runs=runs, total_count=len(runs)))

    def post(url, json, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append((url, json))
        data = {"input_tokens": 123}
        if url == brief.OPENAI:
            data = dict(status="completed", usage=dict(input_tokens=123, output_tokens=321),
                        output=[dict(type="message", content=[dict(type="output_text", text="000001|震荡，关注5日线，量能偏弱")])])
        return SimpleNamespace(status_code=200, json=lambda: data)

    monkeypatch.setattr(brief, "now", lambda: STAMP)
    monkeypatch.setattr(brief.requests, "post", post)
    monkeypatch.setattr(brief.requests, "get", get)
    return env, runs, calls


@pytest.mark.parametrize("event,limit", [("schedule", 5000), ("workflow_dispatch", 2800)])
def test_budget_and_single_generation(deploy, event, limit):
    env, runs, calls = deploy
    env["GITHUB_EVENT_NAME"] = event
    for row in runs:
        row["event"] = event
    result = brief.generate({"000001": {"报价": 10}}, STAMP.date(), env)
    assert result.text == "000001｜震荡，关注5日线，量能偏弱"
    assert [url for url, _ in calls] == [brief.OPENAI + "/input_tokens", brief.OPENAI]
    request = calls[-1][1]
    assert all(request[k] == v for k, v in calls[0][1].items())
    assert request["max_output_tokens"] == limit and request["service_tier"] == "default"
    assert "tools" not in request and request["store"] is False
    assert brief.SLOTS * sum(i * 8 + o * 40 for i, o in brief.LIMITS.values()) == 944_000


@pytest.mark.parametrize("key,value", [("GITHUB_RUN_ID", "3"), ("GITHUB_RUN_ATTEMPT", "2"),
                                       ("GITHUB_REF", "refs/heads/other"), ("LITELLM_MODEL", "other"),
                                       ("GITHUB_EVENT_NAME", "push")])
def test_disallowed_runs(deploy, key, value):
    env, _, calls = deploy
    env[key] = value
    assert isinstance(brief.generate({}, STAMP.date(), env), str)
    assert not calls


def test_exhausted_or_delayed(deploy):
    env, runs, calls = deploy
    runs.append(runs[0])
    assert not brief.has_slot(env, STAMP.date())
    runs.pop()
    runs[1]["created_at"] = "2026-12-20T15:59:59Z"
    assert not brief.has_slot(env, STAMP.date())
    assert not calls


def test_counter_and_midnight_fail_closed(deploy, monkeypatch):
    env, _, calls = deploy
    monkeypatch.setattr(brief, "now", lambda: STAMP.replace(hour=23, minute=59))
    assert "跨日" in brief.generate({}, STAMP.date(), env)
    assert len(calls) == 1
    monkeypatch.setattr(brief, "post", lambda path, *args: {"input_tokens": 12001} if path else pytest.fail())
    assert "超出" in brief.generate({}, STAMP.date(), env)


def test_inputs():
    assert brief.codes("000001，000001 000002") == ["000001", "000002"]
    assert brief.codes("[]") == []
    for bad in ["", "1", "000001;echo", FIVE + ",000006", "000001,$(ls)"]:
        with pytest.raises(ValueError):
            brief.codes(bad)


def test_data_and_routing(deploy, monkeypatch, tmp_path):
    from src.market_analyzer import MarketAnalyzer
    from src.notification import NotificationService
    from src.search_service import SearchService
    from data_provider import DataFetcherManager

    env, _, calls = deploy
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "reports").mkdir()
    monkeypatch.setattr(DataFetcherManager, "get_realtime_quote", lambda *a: None)
    monkeypatch.setattr(DataFetcherManager, "get_stock_name", lambda *a: "测试")
    frame = pd.DataFrame({"close": range(1, 61), "date": range(60)})
    monkeypatch.setattr(DataFetcherManager, "get_daily_data", lambda *a, **kw: (frame, "test"))
    monkeypatch.setattr(SearchService, "search_stock_news", lambda *a, **kw: SimpleNamespace(results=[]))
    monkeypatch.setattr(MarketAnalyzer, "get_market_overview", lambda *a: None)
    monkeypatch.setattr(MarketAnalyzer, "search_market_news", lambda *a: [])
    monkeypatch.setattr(brief, "index_fallback", lambda: {"上证指数": [3000, 1.2]})
    sent = []
    monkeypatch.setattr(NotificationService, "send", lambda _, content, **kw: sent.append(content) or True)
    brief.main()
    prompt = calls[1][1]["input"]
    assert "大盘" in prompt and "上证指数" in prompt and all(code in prompt for code in FIVE.split(","))
    assert '"MA5": 58.0' in prompt and len(sent) == 1 and "量能偏弱" in sent[0]
    assert len(sent[0].splitlines()) == 7 and "$" not in sent[0] and "gpt-" not in sent[0]
    monkeypatch.setenv("BRIEF_CODES", "600519")
    brief.main()
    assert "600519" in calls[3][1]["input"] and "大盘" not in calls[3][1]["input"]
    assert "000001" not in calls[3][1]["input"]
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    brief.main()
    assert len(calls) == 4 and "行情摘要" in sent[-1]


def test_workflow_keeps_schedule_and_exclusive_path():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/00-daily-analysis.yml"
    flow = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [e["cron"] for e in flow[True]["schedule"]] == ["20 1 * * 1-5", "0 4 * * 1-5"]
    step = next(s for s in flow["jobs"]["analyze"]["steps"] if s["name"] == "执行股票分析")
    assert 'exec python -m scripts.actions_brief' in step["run"]
    assert "${{ inputs.brief_codes }}" == step["env"]["BRIEF_CODES"]
    assert "${{ inputs.brief_codes }}" not in step["run"]

def test_index_fallback_preserves_time_and_rejects_mismatches(monkeypatch):
    from data_provider.tencent_fetcher import TencentFetcher

    fields = [""] * 33
    fields[1:4] = ["上证指数", "000001", "3000"]
    fields[30:33] = ["20261218151000", "10", "0.33"]
    row = 'v_sh000001="' + "~".join(fields) + '";'
    bad = row.replace("sh000001", "sz399001").replace("上证指数", "深证成指")
    monkeypatch.setattr(TencentFetcher, "_request_quotes", lambda *a, **kw: row + "\n" + bad)
    assert brief.index_fallback() == {"上证指数（2026-12-18 15:10）": [3000.0, 0.33]}

def test_compact_omissions_untrusted_extras_and_order():
    data = {"000001": {"名称": "公司甲", "报价": 12}, "000002": {"名称": "公司乙"},
            "大盘": {"指数（点位/涨跌%）": {"上证指数": [3010, 0.5]}}}
    text = "总结\n大盘|震荡\n000001|偏弱，关注12元\n000002|强势\n000001|重复\n000003|无关"
    assert brief.compact(data, text).splitlines() == ["大盘｜震荡", "000001 公司甲｜偏弱，关注12元", "000002 公司乙｜行情不足"]
    for bad in ["@all", "https://example.test", "长" * 55]:
        assert bad not in brief.compact(data, "000001|" + bad)
