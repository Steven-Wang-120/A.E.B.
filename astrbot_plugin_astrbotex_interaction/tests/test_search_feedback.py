"""Search-specific journal fences. No host model or control socket is opened."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from astrbot_plugin_astrbotex_interaction.jetmax_client import RequestJournal
from astrbot_plugin_astrbotex_interaction.search_feedback import SearchFeedback, tool_origin


def journal_client(path):
    return SimpleNamespace(journal=RequestJournal(path), peer_id="ex", robot_id="robot", route_ref="r")


@pytest.mark.parametrize("outcome", ["found", "ambiguous", "incomplete"])
def test_other_results_use_the_existing_get_path(tmp_path, outcome):
    client = journal_client(tmp_path / "aeb.db")
    feedback = SearchFeedback(client, None)
    result = {"execution_ref":"e", "search_result":{"execution_ref":"e", "step_ref":"s", "search_outcome":outcome}}
    try:
        assert asyncio.run(feedback.on_result(result, "caller")) is result
        assert feedback.receipt("e", "caller", "s") is None
    finally:
        client.journal.close()


def test_admission_and_origin_commit_together(tmp_path):
    client = journal_client(tmp_path / "aeb.db")
    service = SearchFeedback(client,None)
    origin = {"umo":"sender", "cid":"conversation", "provider_id":"p", "model":"m"}
    token = tool_origin.set(origin)
    journal = client.journal
    try:
        response = {"execution_ref":"e"}
        assert journal.reserve("scope","id","hash") == (True,None)
        def remember():
            service.remember_submission(response, "caller", ["search"])
            raise RuntimeError("interrupted transaction")
        with pytest.raises(RuntimeError):
            journal.finish("scope","id",response,remember=remember)
        assert journal.reserve("scope","id","hash") == (False,None)
        assert service._origin("e","caller") is None
        journal.finish("scope","id",response,remember=lambda:service.remember_submission(response,"caller",["search"]))
        assert journal.reserve("scope","id","hash") == (False,response)
        assert service._origin("e","caller") == dict(origin,step_count=1)
        assert service._origin("e","another-caller") is None
    finally:
        tool_origin.reset(token)
        journal.close()


def test_interrupted_delivery_is_never_blindly_resent(tmp_path):
    path = tmp_path / "aeb.db"
    client = journal_client(path)
    feedback = SearchFeedback(client,None)
    with client.journal.db:
        for step, state in (("s1","sending"), ("s2","attached"), ("s3","delivered")):
            client.journal.db.execute("INSERT INTO search_deliveries VALUES(?,?,?,?,?)",
                (feedback.binding,"e","caller",step,json.dumps({"state":state, "asset_sha256":["original"]})))
    client.journal.close()
    recovered = journal_client(path)
    feedback = SearchFeedback(recovered,None)
    try:
        feedback.start()
        for step in ("s1","s2"):
            assert feedback.receipt("e","caller",step)["reason"] == "model_delivery_unknown"
        assert feedback.receipt("e","caller","s3")["state"] == "delivered"
        assert not feedback.watchers
    finally:
        recovered.journal.close()
