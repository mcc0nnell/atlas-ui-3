# ruff: noqa: F811  (fixtures are imported from test_a2a_routes)
"""Agent Card: legacy auth marker for older clients, and the optional signature."""
from atlas.tests.test_a2a_routes import client_for, runs  # noqa: F401

# --- legacy auth marker (Hermes a2a_discover reads card["security"]) ------------


async def test_card_marks_auth_required_for_legacy_readers(client_for):
    async with client_for() as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
    assert card["security"] == [{"peerBearer": []}]
    assert card["securityRequirements"] == [{"schemes": {"peerBearer": {"list": []}}}]
    assert "peerBearer" in card["securitySchemes"]


