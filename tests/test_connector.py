import asyncio
import json

import httpx
import pytest

from oxygen_mcp.client import OxygenClient
from oxygen_mcp.server import create_server
from oxygen_mcp.text import split_description
from tests.fake_oxygen import FakeOxygen, make_config


def _server(fake: FakeOxygen, **config_overrides):
    config = make_config(**config_overrides)
    client = OxygenClient(config, http=httpx.Client(transport=httpx.MockTransport(fake.handler)))
    return create_server(config, client)


def call(server, name, **args):
    result = asyncio.run(server.call_tool(name, args))
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text) if content else None


def test_search_and_logout_after_each_call():
    fake = FakeOxygen()
    server = _server(fake)
    found = call(server, "search_clients", query="mairie xenia")
    assert found["code"] == "MAIRIEX" if isinstance(found, dict) else found[0]["code"] == "MAIRIEX"
    assert fake.calls[0] == "Login" and fake.calls[-1] == "LogoutImmediate"
    articles = call(server, "search_articles", query="wifi borne")
    first = articles if isinstance(articles, dict) else articles[0]
    assert first["code"] == "AP-WIFI6" and first["prix_ht"] == 189.9


def test_login_refused_is_reported():
    server = _server(FakeOxygen(login_ok=False))
    result = call(server, "search_clients", query="mairie")
    assert "refusée" in result["erreur"]


def test_preview_then_create():
    fake = FakeOxygen()
    server = _server(fake)
    preview = call(server, "preview_quote", client_code="MAIRIEX", title="Wi-Fi mairie", lines=[
        {"article_code": "AP-WIFI6", "quantity": 2},
        {"article_code": "INST-H", "quantity": 2, "comments_after": ["Installation un jour ouvré"]},
    ])
    assert preview["total_ht"] == 509.8 and preview["total_tva"] == 101.96 and preview["total_ttc"] == 611.76
    assert preview["valable_jusqu_au"] > preview["date"]
    # texte long de l'article découpé : désignation + début du texte sur 2 x 48, le reste en commentaire
    kinds = [l["type"] for l in preview["lignes"]]
    assert kinds[0] == "article" and "commentaire" in kinds
    assert all(len(part) <= 48 for l in preview["lignes"] for part in l["texte"].split("\n"))
    assert all(len(l["texte"].split("\n")) <= 2 for l in preview["lignes"])
    assert not fake.set_devis_payloads  # rien d'écrit pendant l'aperçu

    refused = call(server, "create_quote", preview_id=preview["preview_id"], confirm=False)
    assert "non confirmée" in refused["erreur"] and not fake.set_devis_payloads

    created = call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    assert created["numero"] == "DE26000500" and created["controle_oxygene"]["total_ttc"] == 611.76
    xml = fake.set_devis_payloads[0]
    assert "<GCPCLI_CODE>MAIRIEX</GCPCLI_CODE>" in xml and "<MT>379.80</MT>" in xml
    assert "<PENRETARD>3 fois le taux légal</PENRETARD>" in xml

    again = call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    assert "introuvable" in again["erreur"] and len(fake.set_devis_payloads) == 1


def test_create_blocked_when_write_disabled():
    fake = FakeOxygen()
    server = _server(fake, write_enabled=False)
    preview = call(server, "preview_quote", client_code="BOULANG", title="Caisse", lines=[{"article_code": "INST-H", "quantity": 1}])
    assert preview["creation_autorisee"] is False
    result = call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    assert "désactivée" in result["erreur"] and not fake.set_devis_payloads


def test_unknown_article_and_client():
    server = _server(FakeOxygen())
    assert "introuvable" in call(server, "preview_quote", client_code="MAIRIEX", title="x", lines=[{"article_code": "NOPE", "quantity": 1}])["erreur"]
    assert "Aucun client" in call(server, "preview_quote", client_code="NOPE", title="x", lines=[{"article_code": "INST-H", "quantity": 1}])["erreur"]


def test_get_quote_and_list():
    server = _server(FakeOxygen())
    listed = call(server, "list_quotes", client_code="MAIRIEX")
    first = listed if isinstance(listed, dict) else listed[0]
    assert first["numero"] == "DE26000400" and first["total_ht"] == 1234.5
    quote = call(server, "get_quote", numero="DE26000400")
    assert quote["lignes"][0]["code_article"] == "AP-WIFI6"


@pytest.mark.parametrize("text", ["court", "x" * 130, "mot " * 60, "ligne 1\nligne 2\nligne 3"])
def test_split_description_keeps_everything(text):
    primary, comments = split_description(text)
    chunks = [primary, *comments]
    assert all(len(c.split("\n")) <= 2 and all(len(p) <= 48 for p in c.split("\n")) for c in chunks)
    assert "".join(text.split()) == "".join("".join(chunks).split())


def test_search_quote_lines_links_to_quote(monkeypatch):
    from tests import fake_oxygen

    monkeypatch.setattr(fake_oxygen, "QUOTES", fake_oxygen.QUOTES)
    fake = FakeOxygen()
    original = fake.handler

    def handler(request):
        body = request.content.decode()
        if "<table>GCPLDEV</table>" in body and fake.logged_in:
            from tests.fake_oxygen import _result, _xml_row
            row = {"IDENT": "L1", "GCPARTIC_CODE": "AP-WIFI6", "DESIG": "Borne Wi-Fi", "QTE": "2", "PUHT": "189,90",
                   "HT": "379,80", "PIECE_LIEE": "D1", "DATE_CREATION": "2026-11-02T00:00:00"}
            fake.calls.append("GetTable")
            return httpx.Response(200, text=_result("GetTable", "<NewDataSet>" + _xml_row("GCPLDEV", row) + "</NewDataSet>"))
        return original(request)

    fake.handler = handler
    server = _server(fake)
    lines = call(server, "search_quote_lines", keywords="wifi")
    line = lines if isinstance(lines, dict) else lines[0]
    assert line["devis"]["numero"] == "DE26000400" and line["prix_unitaire_ht"] == 189.9


def test_designation_override_and_section_titles():
    fake = FakeOxygen()
    server = _server(fake)
    preview = call(server, "preview_quote", client_code="MAIRIEX", title="Réseau", lines=[
        {"article_code": "INST-H", "quantity": 1, "unit_price_ht": 1190,
         "designation": "PARE-FEU NETGATE 4200 MAX - PFSENSE PLUS",
         "description": "4 ports 2,5 GbE", "comments_before": ["1 - SÉCURITÉ"]},
        {"article_code": "AP-WIFI6", "quantity": 2, "comments_before": ["OPTION 1 - NON INCLUSE"]},
    ])
    lignes = preview["lignes"]
    assert lignes[0] == {"type": "commentaire", "texte": "1 - SÉCURITÉ"}
    assert lignes[1]["texte"] == "PARE-FEU NETGATE 4200 MAX - PFSENSE PLUS\n4 ports 2,5 GbE"
    assert lignes[1]["total_ht"] == 1190
    assert lignes[2] == {"type": "commentaire", "texte": "OPTION 1 - NON INCLUSE"}
    assert preview["total_ht"] == 1190 + 2 * 189.9
    created = call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    xml = fake.set_devis_payloads[0]
    assert "<DESIG>PARE-FEU NETGATE 4200 MAX - PFSENSE PLUS\n4 ports 2,5 GbE</DESIG>" in xml
    assert xml.index("1 - SÉCURITÉ") < xml.index("PARE-FEU NETGATE")
