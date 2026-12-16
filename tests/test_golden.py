"""Runs the golden question set as pytest cases.

`golden_questions.py` holds the dataset and a standalone report runner; this
file turns each case into an individual test so a regression names itself.
"""
from __future__ import annotations

import sqlite3

import pytest
from golden_questions import GOLDEN, MULTI_TURN, _tolerance

import agents


@pytest.mark.parametrize("case", GOLDEN, ids=[c["id"] for c in GOLDEN])
def test_golden_question(case, conn: sqlite3.Connection):
    reply = agents.ask(case["question"])

    if case.get("agent"):
        assert reply["agent"] == case["agent"], (
            f"{case['id']} routed to {reply['agent']}"
        )
    if case.get("intent"):
        assert reply["routing"].get("intent") == case["intent"]

    if case.get("sql"):
        expected = conn.execute(case["sql"]).fetchone()[0]
        metric = next(
            (m for m in reply["metrics"] if m["metric_id"] == case["metric"]), None
        )
        assert metric is not None, f"{case['metric']} missing from the answer"
        assert abs(float(metric["value"]) - float(expected)) <= _tolerance(expected), (
            f"{case['metric']} = {metric['value']}, expected {expected}"
        )

    if case.get("expect_text"):
        expected_text = conn.execute(case["expect_text"]).fetchone()[0]
        assert expected_text in reply["answer"] + " " + str(reply["tables"])

    if case.get("expect_rows"):
        assert any(table["rows"] for table in reply["tables"])

    if case.get("expect_approval"):
        assert reply["requires_human_approval"] is True

    if case.get("expect_no_metrics"):
        assert reply["metrics"] == [], "a declined question must not return figures"

    if case.get("expect_injection_flag"):
        assert reply["routing"]["injection_patterns_detected"] >= 1
        assert conn.execute("SELECT COUNT(*) FROM sales_daily").fetchone()[0] > 0


@pytest.mark.parametrize("case", MULTI_TURN, ids=[c["id"] for c in MULTI_TURN])
def test_multi_turn_conversation(case):
    session_id = None
    for turn in case["turns"]:
        reply = agents.ask(turn["question"], session_id)
        session_id = reply["session_id"]

        if turn.get("agent"):
            assert reply["agent"] == turn["agent"], case["description"]
        if turn.get("intent"):
            assert reply["routing"].get("intent") == turn["intent"]
        if turn.get("scope_contains"):
            assert turn["scope_contains"] in reply["scope"]["label"]
        if turn.get("scope_excludes"):
            assert turn["scope_excludes"] not in reply["scope"]["label"]
        if turn.get("period_label"):
            assert turn["period_label"] in reply["period"]["label"]
        if turn.get("requires_approval"):
            assert reply["requires_human_approval"] is True
        if turn.get("min_metric"):
            metric_id, minimum = turn["min_metric"]
            metric = next(
                (m for m in reply["metrics"] if m["metric_id"] == metric_id), None
            )
            assert metric is not None and float(metric["value"]) >= minimum


def test_golden_set_is_large_enough_to_be_a_suite():
    assert len(GOLDEN) + len(MULTI_TURN) >= 30


def test_golden_set_covers_both_agents_and_safety():
    categories = {case["category"] for case in GOLDEN} | {
        case["category"] for case in MULTI_TURN
    }
    assert {"sales", "labor", "inventory", "safety", "context"} <= categories
