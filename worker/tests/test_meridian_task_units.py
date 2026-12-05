# ABOUTME: Tests for task-level session units (experiment): cut at human prompts, merge throwaway
# ABOUTME: prompts, phase-split big tasks, extractive tiny tasks, linked subagents folded into parent.

from src.jobs.meridian_reader import iter_task_units, _record_text


def _r(uuid, typ, content, ts, agent="main", **raw_extra):
    raw = {"type": typ, "uuid": uuid, "message": {"role": typ, "content": content}, **raw_extra}
    return {"uuid": uuid, "agent_id": agent, "sort_ts": ts, "seq": 1, "type": typ, "raw": raw}


def _prompt(uuid, text, ts, **kw):
    return _r(uuid, "user", text, ts, **kw)


def _say(uuid, text, ts, agent="main"):
    return _r(uuid, "assistant", [{"type": "text", "text": text}], ts, agent=agent)


MAIN = {"agent_id": "main", "agent_type": None, "parent_tool_use_id": None}


def test_cuts_at_human_prompts_and_carries_prompt_and_time():
    recs = [_prompt("p1", "build the parser", "2026-11-30T10:00:00Z"),
            _say("a1", "x" * 3000, "2026-11-30T10:01:00Z"),
            _prompt("p2", "now add tests", "2026-11-30T11:00:00Z"),
            _say("a2", "y" * 3000, "2026-11-30T11:05:00Z")]
    units = iter_task_units(recs, [MAIN])
    assert [u["task"] for u in units] == [0, 1]
    assert [u["seq"] for u in units] == [0, 1]
    assert units[0]["prompt"] == "build the parser"
    assert units[1]["occurred_at"] == "2026-11-30 11:00:00"   # created_at format, for slicing
    assert units[1]["ended_at"] == "2026-11-30 11:05:00"
    assert all(u["agent_id"] == "main" and u["content_hash"] for u in units)


def test_throwaway_prompts_merge_into_previous_task():
    recs = [_prompt("p1", "build the parser", "2026-11-30T10:00:00Z"),
            _say("a1", "x" * 3000, "2026-11-30T10:01:00Z"),
            _prompt("p2", "yes go ahead", "2026-11-30T10:02:00Z"),
            _say("a2", "y" * 3000, "2026-11-30T10:03:00Z")]
    units = iter_task_units(recs, [MAIN])
    assert len(units) == 1 and "y" * 100 in units[0]["text"]


def test_tiny_task_is_extractive_no_model_call():
    recs = [_prompt("p1", "can it be private?", "2026-11-30T10:00:00Z"),
            _say("a1", "Yes, set visibility to private.", "2026-11-30T10:00:05Z")]
    (u,) = iter_task_units(recs, [MAIN])
    assert u["extractive"] and "can it be private?" in u["extractive"]
    assert "Yes, set visibility to private." in u["extractive"]


def test_big_task_splits_into_ordered_phases():
    recs = [_prompt("p1", "do the big refactor", "2026-11-30T10:00:00Z")]
    recs += [_say(f"a{i}", "z" * 4000, f"2026-11-30T10:{i:02d}:00Z") for i in range(1, 10)]
    units = iter_task_units(recs, [MAIN], phase_chars=12000)
    assert len(units) >= 3
    assert {u["task"] for u in units} == {0}
    assert [u["phase"] for u in units] == list(range(len(units)))
    assert [u["seq"] for u in units] == list(range(len(units)))
    assert all(len(u["text"]) <= 12000 + 4100 for u in units)
    assert not any(u["extractive"] for u in units)


def test_linked_subagents_are_not_units_but_unlinked_roots_are():
    recs = [_prompt("p1", "investigate", "2026-11-30T10:00:00Z"),
            _say("a1", "x" * 3000, "2026-11-30T10:01:00Z"),
            _say("s1", "sub work " * 400, "2026-11-30T10:02:00Z", agent="sub1"),
            _say("o1", "orphan work " * 400, "2026-11-30T10:03:00Z", agent="orph")]
    agents = [MAIN, {"agent_id": "sub1", "parent_tool_use_id": "tu1"},
              {"agent_id": "orph", "parent_tool_use_id": None}]
    units = iter_task_units(recs, agents, linked={"sub1"})
    assert {u["agent_id"] for u in units} == {"main", "orph"}


def test_meta_and_command_lines_are_not_prompts_and_meta_not_rendered():
    recs = [_prompt("e1", "<environment_context>cwd</environment_context>", "2026-11-30T10:00:00Z",
                    isMeta=True),
            _prompt("p1", "real ask", "2026-11-30T10:00:01Z"),
            _prompt("c1", "<command-name>/clear</command-name>", "2026-11-30T10:00:02Z"),
            _say("a1", "x" * 3000, "2026-11-30T10:00:03Z")]
    units = iter_task_units(recs, [MAIN])
    assert len(units) == 1 and units[0]["prompt"] == "real ask"
    assert _record_text(recs[0]) == ""


def test_parse_error_records_render_as_nothing():
    rec = {"uuid": None, "agent_id": "main", "kind": "parse_error", "raw": "not json at all"}
    assert _record_text(rec) == ""


def test_oversized_record_is_split_across_phases():
    recs = [_prompt("p1", "write it", "2026-11-30T10:00:00Z"),
            _say("a1", "q" * 30000, "2026-11-30T10:01:00Z")]
    units = iter_task_units(recs, [MAIN], phase_chars=12000)
    assert len(units) == 3
    assert sum(u["text"].count("q") for u in units) == 30000


def test_same_later_phase_under_different_prompts_hashes_differently():
    body = [_say("a1", "x" * 3000, "2026-11-30T10:01:00Z"), _say("a2", "y" * 3000, "2026-11-30T10:02:00Z")]
    t1 = iter_task_units([_prompt("p1", "task one", "2026-11-30T10:00:00Z")] + body, [MAIN], phase_chars=4000)
    t2 = iter_task_units([_prompt("p1", "task two", "2026-11-30T10:00:00Z")] + body, [MAIN], phase_chars=4000)
    assert t1[1]["text"] == t2[1]["text"]           # the later phase carries no prompt text
    assert t1[1]["content_hash"] != t2[1]["content_hash"]


def test_interrupt_notice_is_not_a_new_task():
    recs = [_prompt("p1", "refactor the gateway", "2026-11-30T10:00:00Z"),
            _say("a1", "x" * 3000, "2026-11-30T10:01:00Z"),
            _prompt("i1", "[Request interrupted by user for tool use]", "2026-11-30T10:02:00Z"),
            _say("a2", "y" * 3000, "2026-11-30T10:03:00Z")]
    units = iter_task_units(recs, [MAIN])
    assert len(units) == 1 and units[0]["prompt"] == "refactor the gateway"
