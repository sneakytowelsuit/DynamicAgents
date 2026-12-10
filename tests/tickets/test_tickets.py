from __future__ import annotations

import time

from .conftest import Desk, Signer, result


def sc(resp):  # structured content of a successful tool call
    r = result(resp)
    assert not r.get("isError"), r
    return r["structuredContent"]


def test_unauthenticated_and_bad_tokens_get_401(desk: Desk) -> None:
    assert desk.call("whoami")["http"] == 401
    assert desk.call("whoami", token="garbage")["http"] == 401
    expired = desk.kc.sign(
        {"iss": "http://localhost:8180/realms/hollow", "sub": "a", "aud": "tickets-mcp"}, ttl=-60
    )
    assert desk.call("whoami", token=expired)["http"] == 401


def test_wrong_audience_and_issuer_rejected(desk: Desk) -> None:
    iss = "http://localhost:8180/realms/hollow"
    bad_aud = desk.kc.sign({"iss": iss, "sub": "a", "aud": "hollow-api"})
    bad_iss = desk.kc.sign({"iss": "http://evil/realms/x", "sub": "a", "aud": "tickets-mcp"})
    assert desk.call("whoami", token=bad_aud)["http"] == 401
    assert desk.call("whoami", token=bad_iss)["http"] == 401


def test_token_signed_by_unknown_key_rejected(desk: Desk) -> None:
    forged = Signer("not-keycloak").sign(  # valid RS256, but not a key in the Keycloak JWKS
        {"iss": "http://localhost:8180/realms/hollow", "sub": "a", "aud": "tickets-mcp"}
    )
    assert desk.call("whoami", token=forged)["http"] == 401


def test_whoami_reports_what_was_seen(desk: Desk) -> None:
    out = sc(desk.call("whoami", token=desk.user_token()))
    assert out["sub"] == "alice-id" and out["preferred_username"] == "alice"
    assert out["azp"] == "hollow-runtime" and out["act"] is None
    assert out["aud"] == ["tickets-mcp"]
    assert out["attribution"]["sub"] == "alice-id"


def test_create_and_list_only_own(desk: Desk) -> None:
    alice, bob = desk.user_token("alice-id"), desk.user_token("bob-id")
    t = sc(desk.call("create_ticket", {"title": "Printer", "body": "jam"}, alice))["ticket"]
    assert t["owner"] == t["created_by"] == "alice-id" and t["created_via"] is None
    mine = sc(desk.call("list_my_tickets", token=alice))["tickets"]
    assert [x["id"] for x in mine] == [t["id"]]
    assert sc(desk.call("list_my_tickets", token=bob))["tickets"] == []


def test_act_claim_in_token_sets_created_via(desk: Desk) -> None:
    tok = desk.user_token(act={"sub": "hollow-agent"})
    out = sc(desk.call("create_ticket", {"title": "t", "body": "b"}, tok))
    assert out["ticket"]["created_via"] == "hollow-agent"
    assert out["attribution"]["act_source"] == "token"


def test_attestation_fallback_supplies_actor_and_approvals(desk: Desk) -> None:
    att = desk.attestation("alice-id", approvals=["ap-1", "ap-2"])
    out = sc(
        desk.call(
            "create_ticket",
            {"title": "t", "body": "b"},
            desk.user_token(),
            headers={"X-Hollow-Actor": att},
        )  # fmt: skip
    )
    t = out["ticket"]
    assert t["created_by"] == "alice-id" and t["created_via"] == "hollow-agent"
    assert t["approvals"] == ["ap-1", "ap-2"]
    assert out["attribution"]["act_source"] == "attestation"
    assert out["attribution"]["attestation_verified"] is True


def test_token_act_wins_over_attestation(desk: Desk) -> None:
    att = desk.attestation("alice-id", approvals=["ap-9"])
    tok = desk.user_token(act={"sub": "other-agent"})
    hdrs = {"X-Hollow-Actor": att}
    out = sc(desk.call("create_ticket", {"title": "t", "body": "b"}, tok, headers=hdrs))
    assert out["ticket"]["created_via"] == "other-agent"
    assert out["ticket"]["approvals"] == ["ap-9"]


def test_attestation_for_other_subject_or_bad_signature_rejected(desk: Desk) -> None:
    other = desk.attestation("mallory-id")
    r = desk.call("whoami", token=desk.user_token(), headers={"X-Hollow-Actor": other})
    assert r["http"] == 401
    forged = desk.kc.sign(  # right claims, but signed by Keycloak's key, not hollow's
        {"iss": "hollow-runtime", "sub": "alice-id", "aud": "tickets-mcp",
         "act": {"sub": "hollow-agent"}}
    )  # fmt: skip
    r = desk.call("whoami", token=desk.user_token(), headers={"X-Hollow-Actor": forged})
    assert r["http"] == 401


def test_close_stale_is_agent_only(desk: Desk) -> None:
    old = desk.db.create(
        title="old", body="", owner="alice-id", created_by="alice-id", created_via=None,
        approvals=[], created_at=time.time() - 40 * 86400,
    )  # fmt: skip
    new = desk.db.create(
        title="new", body="", owner="alice-id", created_by="alice-id", created_via=None,
        approvals=[],
    )  # fmt: skip
    user = result(desk.call("close_stale_tickets", {"older_than_days": 30}, desk.user_token()))
    assert user["isError"] is True and "agent identity" in user["content"][0]["text"]
    assert desk.db.get(old["id"])["status"] == "open"

    out = sc(desk.call("close_stale_tickets", {"older_than_days": 30}, desk.agent_token()))
    assert out["closed"] == [old["id"]] and out["closed_by"] == "hollow-agent"
    assert desk.db.get(old["id"])["closed_by"] == "hollow-agent"
    assert desk.db.get(new["id"])["status"] == "open"


def test_records_requires_token_and_shows_provenance(desk: Desk) -> None:
    sc(desk.call("create_ticket", {"title": "t", "body": "b"}, desk.user_token()))
    assert desk.client.get("/records").status_code == 401
    r = desk.client.get("/records", headers={"Authorization": f"Bearer {desk.user_token()}"})
    assert r.status_code == 200 and r.json()["tickets"][0]["created_by"] == "alice-id"
    assert desk.client.get("/healthz").status_code == 200


def test_initialize_and_tools_list_like_a_real_client(desk: Desk) -> None:
    h = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {desk.user_token()}",
    }
    init = desk.client.post(
        "/mcp", headers=h,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "t", "version": "0"}}},
    )  # fmt: skip
    assert init.status_code == 200 and init.json()["result"]["serverInfo"]["name"] == "tickets"
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    lst = desk.client.post("/mcp", headers=h, json=body)
    names = {t["name"] for t in lst.json()["result"]["tools"]}
    assert names == {"whoami", "list_my_tickets", "create_ticket", "close_stale_tickets"}


def test_attestation_for_another_audience_rejected(desk: Desk) -> None:
    """An attestation minted for a different downstream server must not be replayable here."""
    token, _, _ = desk.hollow.sign(
        user_sub="alice-id", agent_id="hollow-agent", audience="other-mcp"
    )
    r = desk.call("whoami", token=desk.user_token(), headers={"X-Hollow-Actor": token})
    assert r["http"] == 401


def test_agent_token_plus_attestation_acts_for_the_user(desk: Desk) -> None:
    """agent_for_user fallback: the agent's own token + hollow's attestation naming alice."""
    att = desk.attestation("alice-id", approvals=["ap-7"])
    out = sc(desk.call("create_ticket", {"title": "t", "body": "b"},
                       token=desk.agent_token(), headers={"X-Hollow-Actor": att}))  # fmt: skip
    a = out["attribution"]
    assert a["sub"] == "alice-id" and a["azp"] == "hollow-agent"
    assert a["act"] == {"sub": "hollow-agent"} and a["act_source"] == "attestation"
    assert out["ticket"]["created_by"] == "alice-id"
    assert out["ticket"]["created_via"] == "hollow-agent"
    assert out["ticket"]["approvals"] == ["ap-7"]


def test_only_the_agent_client_can_act_for_another_user(desk: Desk) -> None:
    """A non-agent caller can't use an attestation to impersonate someone else."""
    att = desk.attestation("mallory-id")
    r = desk.call("whoami", token=desk.user_token(), headers={"X-Hollow-Actor": att})
    assert r["http"] == 401
    other_client = desk.kc.sign(
        {"iss": "http://localhost:8180/realms/hollow", "sub": "sa-x", "aud": "tickets-mcp",
         "azp": "some-other-client"}
    )  # fmt: skip
    r = desk.call("whoami", token=other_client, headers={"X-Hollow-Actor": att})
    assert r["http"] == 401

