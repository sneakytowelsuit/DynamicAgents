import json

import httpx

from hollow.identity import ActorSigner, jwks_app, verify_attestation
from hollow.identity.config import AttestationConfig


def test_key_file_generated_then_reused(tmp_path):
    cfg = AttestationConfig(key_file=str(tmp_path / "id" / "k.pem"))
    a = ActorSigner.from_config(cfg, env={})
    b = ActorSigner.from_config(cfg, env={})
    assert a.kid == b.kid and (tmp_path / "id" / "k.pem").stat().st_mode & 0o777 == 0o600


def test_key_from_env(tmp_path):
    from cryptography.hazmat.primitives import serialization

    s = ActorSigner.generate()
    pem = s._key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    got = ActorSigner.from_config(AttestationConfig(), env={"HOLLOW_ACTOR_KEY": pem})
    assert got.kid == s.kid


def test_jwks_has_only_public_material():
    j = ActorSigner.generate().jwks()
    assert "d" not in j["keys"][0] and j["keys"][0]["alg"] == "ES256"


async def test_jwks_app_serves_and_verifies():
    s = ActorSigner.generate()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=jwks_app(s)), base_url="http://t"
    ) as c:
        r = await c.get("/.well-known/hollow-jwks.json")
        assert r.status_code == 200
        tok, jti, _ = s.sign(user_sub="u", agent_id="hollow-agent", audience="a")
        assert verify_attestation(tok, r.json(), audience="a")["jti"] == jti
        assert (await c.get("/nope")).status_code == 404
        json.dumps(r.json())


def test_generated_key_file_is_owner_only_and_tightened(tmp_path):
    import stat

    from hollow.identity.attestation import ActorSigner
    from hollow.identity.config import AttestationConfig

    f = tmp_path / "identity" / "actor-key.pem"
    cfg = AttestationConfig(key_file=str(f))
    ActorSigner.from_config(cfg, env={})
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700
    f.chmod(0o644)  # a loose existing key file is tightened on load
    ActorSigner.from_config(cfg, env={})
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
