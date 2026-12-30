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


def call(server, tool_name, /, **args):
    result = asyncio.run(server.call_tool(tool_name, args))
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
    article = next(l for l in quote["lignes"] if l["type"] == "article")
    assert article["code_article"] == "AP-WIFI6" and article["remise_pct"] == 10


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


def test_list_operations_and_test_connection():
    server = _server(FakeOxygen())
    result = call(server, "list_oxygen_operations", search="setclient")
    assert result["nombre"] == 1 and result["operations"][0]["operation"] == "SetClient"
    assert result["operations"][0]["description"] == "Crée ou modifie un client"
    assert "SetDevis" in call(server, "oxygen_test_connection")["operations"]


def test_discount_in_preview_and_xml():
    fake = FakeOxygen()
    server = _server(fake)
    preview = call(server, "preview_quote", client_code="MAIRIEX", title="Remise", lines=[
        {"article_code": "INST-H", "quantity": 2, "unit_price_ht": 100, "discount_pct": 15, "designation": "Pose"},
    ])
    assert preview["total_ht"] == 170 and preview["lignes"][0]["remise_pct"] == 15
    call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    xml = fake.set_devis_payloads[0]
    assert "<TAUX_REMISE>15.00</TAUX_REMISE>" in xml and "<HT>170.00</HT>" in xml
    with pytest.raises(Exception):
        call(server, "preview_quote", client_code="MAIRIEX", title="x", lines=[
            {"article_code": "INST-H", "quantity": 1, "discount_pct": 101}])


def test_create_reports_gap_with_oxygen_totals():
    fake = FakeOxygen()
    server = _server(fake)
    preview = call(server, "preview_quote", client_code="MAIRIEX", title="Écart", lines=[
        {"article_code": "INST-H", "quantity": 1, "designation": "Pose"}])
    created = call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    # le faux Oxygène relit toujours 509,80 HT : l'écart avec l'aperçu (65 HT) doit être signalé
    assert created["controle_oxygene"]["ecarts_avec_l_apercu"]["total_ht"] == {"apercu": 65.0, "oxygene": 509.8}


def test_quote_as_template_round_trip():
    fake = FakeOxygen()
    server = _server(fake)
    template = call(server, "quote_as_template", numero="DE26000400")
    assert template["client_code"] == "MAIRIEX" and template["title"] == "Wi-Fi salle des fêtes"
    first, second = template["lines"]
    assert first["comments_before"] == ["1 - MATÉRIEL"] and first["comments_after"] == ["Garantie 2 ans"]
    assert first["designation"] == "Borne Wi-Fi 6 Ubiquiti U6-Pro" and first["description"] == "PoE, plafond"
    assert first["unit_price_ht"] == 175 and first["discount_pct"] == 10 and first["supplier_reference"] == "U6-PRO"
    assert second["article_code"] == "INST-H" and second["quantity"] == 6

    # duplication pour un autre client, avec une quantité changée
    second["quantity"] = 8
    preview = call(server, "preview_quote", client_code="BOULANG", title="Copie", lines=template["lines"])
    assert preview["total_ht"] == round(4 * 175 * 0.9 + 8 * 65, 2)
    textes = [l["texte"] for l in preview["lignes"]]
    assert textes[0] == "1 - MATÉRIEL" and textes[1] == "Borne Wi-Fi 6 Ubiquiti U6-Pro\nPoE, plafond"
    assert textes[2] == "Garantie 2 ans"
    assert not fake.set_devis_payloads


def test_read_oxygen_table_is_read_only_and_bounded():
    fake = FakeOxygen()
    server = _server(fake)
    result = call(server, "read_oxygen_table", table="GCPEFAC", filter="GCPCLI_CODE='MAIRIEX'", fields=["NUMERO_DOC", "HT"])
    assert result["lignes"] == [{"NUMERO_DOC": "FA26000100", "HT": "800,00"}]
    assert "refusé" in call(server, "read_oxygen_table", table="GCPEFAC", filter="1=1; DELETE FROM GCPEFAC")["erreur"]
    assert "invalide" in call(server, "read_oxygen_table", table="GCPEFAC; DROP")["erreur"]
    assert "erreur" in call(server, "read_oxygen_table", table="INCONNUE")
    assert "SetDevis" not in fake.calls


def test_oxygen_read_only_allows_read_operations():
    fake = FakeOxygen()
    server = _server(fake)
    result = call(server, "oxygen_read", operation="GetClient", parameters={"IDENT": "C1"})
    assert result == {"GCPCLI": [{"IDENT": "C1", "CODE": "MAIRIEX", "GCPADR": [{"VILLE": "Strasbourg"}]}]}
    assert "lecture autorisée" in call(server, "oxygen_read", operation="SetTable", parameters={"data": "x"})["erreur"]
    assert "Paramètres inconnus" in call(server, "oxygen_read", operation="GetClient", parameters={"X": "1"})["erreur"]
    assert "n'existe pas" in call(server, "oxygen_read", operation="GetInconnu")["erreur"]
    assert "SetTable" not in fake.calls


def test_export_quote_pdf(tmp_path, monkeypatch):
    from oxygen_mcp import client as client_module

    monkeypatch.setattr(client_module, "PDF_POLL_SECONDS", 0)
    fake = FakeOxygen()
    server = _server(fake, pdf_dir=str(tmp_path))
    choice = call(server, "export_quote_pdf", numero="DE26000400")
    assert choice["modeles"]["ETATS"][0]["FICHIER"] == "devis.rpt" and not list(tmp_path.iterdir())
    done = call(server, "export_quote_pdf", numero="DE26000400", template="devis.rpt")
    assert done["taille_octets"] > 0 and open(done["pdf"], "rb").read().startswith(b"%PDF")
    assert fake.pdf_request == ("GCPEDEV", "devis.rpt", "D1") and fake.pdf_polls == 2
    assert "Wi-Fi" not in done["pdf"] and "DE26000400" in done["pdf"]


def _server_with_dirs(fake, tmp_path, **overrides):
    return _server(fake, pdf_dir=str(tmp_path / "pdf"), **overrides)


def test_chapters_in_preview_and_xml():
    fake = FakeOxygen()
    server = _server(fake)
    preview = call(server, "preview_quote", client_code="MAIRIEX", title="Chapitres", lines=[
        {"article_code": "AP-WIFI6", "quantity": 2, "chapter": "MATERIEL ET INSTALLATION", "designation": "Borne"},
        {"article_code": "INST-H", "quantity": 1, "chapter": "MATERIEL ET INSTALLATION", "designation": "Pose"},
        {"article_code": "INST-H", "quantity": 1, "unit_price_ht": 30, "chapter": "ABONNEMENT MENSUEL", "designation": "Suivi"},
    ])
    kinds = [l["type"] for l in preview["lignes"]]
    assert kinds == ["chapitre", "article", "article", "total_chapitre", "chapitre", "article", "total_chapitre"]
    assert preview["lignes"][3] == {"type": "total_chapitre", "texte": "Total MATERIEL ET INSTALLATION", "total_ht": 444.8}
    call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    xml = fake.set_devis_payloads[0]
    assert "<STYLE>3</STYLE>" in xml and "<STYLE>4</STYLE>" in xml and "<CHAPITRE>2</CHAPITRE>" in xml
    assert "<MT>444.80</MT>" in xml


def test_template_keeps_chapters_and_free_items(monkeypatch):
    from oxygen_mcp.quote import quote_to_template

    header = {"NUMERO_DOC": "26000448", "GCPCLI_CODE": "BURELAND", "DESIG": "Backup"}
    lines = [
        {"NUMERO": "00000487|01000", "DESIG": "MATERIEL ET INSTALLATION ", "STYLE": "3", "CHAPITRE": "1"},
        {"NUMERO": "00000487|02000", "GCPARTIC_CODE": "SIM", "DESIG": "CARTE SIM / OFFERTE", "QTE": "1.00", "PUHT": "9.00", "TAUX_REMISE": "100.00", "STYLE": "0"},
        {"NUMERO": "00000487|03000", "DESIG": "", "STYLE": "2"},
        {"NUMERO": "00000487|04000", "DESIG": "Total MATERIEL ET INSTALLATION", "STYLE": "4"},
        {"NUMERO": "00000487|05000", "DESIG": "ABONNEMENT MENSUEL", "STYLE": "3"},
        {"NUMERO": "00000487|0:000", "GCPARTIC_CODE": "BACKUP", "DESIG": "BACKUP 250G", "QTE": "1.00", "PUHT": "85.00", "STYLE": "0"},
    ]
    template = quote_to_template(header, lines)
    first, second = template["lines"]
    assert first["chapter"] == "MATERIEL ET INSTALLATION" and first["discount_pct"] == 100 and first["comments_after"] == []
    assert second["chapter"] == "ABONNEMENT MENSUEL"


def test_quote_update_keeps_number_backs_up_and_checks(tmp_path):
    fake = FakeOxygen()
    server = _server_with_dirs(fake, tmp_path)
    template = call(server, "quote_as_template", numero="DE26000400")
    template["lines"][1]["quantity"] = 8
    refused = call(server, "create_quote", preview_id=call(server, "preview_quote_update", numero="DE26000400", lines=template["lines"])["preview_id"], confirm=True)
    assert "apply_quote_update" in refused["erreur"]

    preview = call(server, "preview_quote_update", numero="DE26000400", lines=template["lines"], title="Wi-Fi v2")
    assert preview["modification_du_devis"] == "DE26000400" and preview["avant"]["total_ht"] == 1234.5
    assert call(server, "apply_quote_update", preview_id=preview["preview_id"])["erreur"].startswith("Modification non confirmée")
    assert not fake.set_devis_payloads
    done = call(server, "apply_quote_update", preview_id=preview["preview_id"], confirm=True)
    xml = fake.set_devis_payloads[0]
    assert "<IDENT>D1</IDENT>" in xml and "<NUMERO_DOC>DE26000400</NUMERO_DOC>" in xml and "<DESIG>Wi-Fi v2</DESIG>" in xml
    assert "<GCPLDEV><IDENT></IDENT><NUMERO></NUMERO><GCPARTIC_IDENT>" in xml and "<QTE_TRF>8.00</QTE_TRF>" in xml
    assert done["modifie"] and open(done["sauvegarde_avant"], encoding="utf-8").read().startswith("<")
    # le faux Oxygène relit l'ancien total : l'écart doit être signalé
    assert any("total HT" in a for a in done["controle_oxygene"]["anomalies"])


def test_update_refused_on_validated_quote():
    fake = FakeOxygen()
    fake.tables["GCPEDEV"][0]["VALIDEE"] = "1"
    server = _server(fake)
    result = call(server, "preview_quote_update", numero="DE26000400", lines=[{"article_code": "INST-H", "quantity": 1}])
    assert "validé" in result["erreur"]


def test_refusal_validation_and_transformation():
    fake = FakeOxygen()
    server = _server(fake)
    unknown = call(server, "prepare_quote_refusal", numero="DE26000400", motif_code="NOPE")
    assert {"code": "PRIX", "libelle": "TARIFS OFFRE CONCURRENTE MOINS CHERE"} in unknown["motifs"]

    invoice = call(server, "prepare_quote_transformation", numero="DE26000400", target="facture", date="2026-12-15")
    assert "avoir" in invoice["attention"] and not fake.writes
    assert "non confirmée" in call(server, "confirm_oxygen_action", action_id=invoice["action_id"])["erreur"]
    done = call(server, "confirm_oxygen_action", action_id=invoice["action_id"], confirm=True)
    assert done["piece_creee"][0]["numero"] == "FA26000999" and fake.transform_date.startswith("2026-12-15")
    assert "introuvable" in call(server, "confirm_oxygen_action", action_id=invoice["action_id"], confirm=True)["erreur"]

    refusal = call(server, "prepare_quote_refusal", numero="DE26000400", motif_code="prix")
    done = call(server, "confirm_oxygen_action", action_id=refusal["action_id"], confirm=True)
    assert done["etat_dans_oxygene"] == "refusé"
    assert "déjà refusé" in call(server, "prepare_quote_validation", numero="DE26000400")["erreur"]


def test_actions_blocked_when_write_disabled():
    fake = FakeOxygen()
    server = _server(fake, write_enabled=False)
    action = call(server, "prepare_quote_validation", numero="DE26000400")
    assert action["ecriture_autorisee"] is False
    assert "désactivées" in call(server, "confirm_oxygen_action", action_id=action["action_id"], confirm=True)["erreur"]
    assert not fake.writes


def test_client_creation_and_update(tmp_path):
    fake = FakeOxygen()
    fake.live_clients = True
    # adresse de banque avec le même COMPOSANT_IDENT que le futur client : ne doit pas être prise
    fake.tables["GCPADR"].append({"IDENT": "BANK", "COMPOSANT": "GCPBANQ", "COMPOSANT_IDENT": "N3"})
    server = _server_with_dirs(fake, tmp_path)
    assert "existe déjà" in call(server, "prepare_client_creation", code="MAIRIEX", name="x", family_code="ADM",
                                 address="a", postal_code="1", city="c")["erreur"]
    action = call(server, "prepare_client_creation", code="bainsmuni", name="Bains Municipaux", family_code="adm",
                  address="10 Bd de la Victoire", postal_code="67000", city="Strasbourg", siret="84814574400027")
    assert action["client"]["famille"] == "ADM - Administration" and action["client"]["regime_fiscal"] == "Virement 30 jours"
    done = call(server, "confirm_oxygen_action", action_id=action["action_id"], confirm=True)
    assert done["cree"] and "attention" not in done and len(done["etapes"]) == 3
    created = next(c for c in fake.tables["GCPCLI"] if c["CODE"] == "BAINSMUNI")
    address = next(a for a in fake.tables["GCPADR"] if a["COMPOSANT_IDENT"] == created["IDENT"] and a["COMPOSANT"] == "GCPCLI")
    assert created["GCPADRF_IDENT"] == address["IDENT"] and address["VILLE"] == "STRASBOURG"
    assert done["etapes"][2].endswith("vérifié")

    update = call(server, "prepare_client_update", code="MAIRIEX", client_fields={"DESIG": "Mairie de Xénia-les-Bains"},
                  address_fields={"CP": "67100"})
    assert update["fiche"]["DESIG"] == {"avant": "Mairie de Xénia", "apres": "Mairie de Xénia-les-Bains"}
    assert "ne peut pas" in call(server, "prepare_client_update", code="MAIRIEX", client_fields={"CODE": "X"})["erreur"]
    done = call(server, "confirm_oxygen_action", action_id=update["action_id"], confirm=True)
    assert done["modifie"] and "champs_non_pris_en_compte" not in done
    assert fake.tables["GCPCLI"][0]["DESIG"] == "Mairie de Xénia-les-Bains" and fake.tables["GCPADR"][0]["CP"] == "67100"
    assert "SetDevis" not in fake.calls


def test_refused_write_is_reported():
    fake = FakeOxygen()
    server = _server(fake)
    update = call(server, "prepare_client_update", code="MAIRIEX", address_fields={"VILLE": "REFUSE"})
    done = call(server, "confirm_oxygen_action", action_id=update["action_id"], confirm=True)
    assert "Ville refusée" in done["erreur"]


def test_diagnose_quote_update_only_on_test_quotes():
    fake = FakeOxygen()
    server = _server(fake)
    lines = [{"article_code": "INST-H", "quantity": 1, "designation": "Pose"}]
    assert "TEST CLAUDE" in call(server, "diagnose_quote_update", numero="DE26000400", lines=lines, variant="base", confirm=True)["erreur"]
    fake.tables["GCPEDEV"][0]["DESIG"] = "TEST CLAUDE - essai"
    result = call(server, "diagnose_quote_update", numero="DE26000400", lines=lines, variant="numeros", confirm=True)
    assert result["operation"] == "SetDevis" and "<NUMERO>D1|00001</NUMERO>" in fake.set_devis_payloads[0]
    assert "erreur" in call(server, "diagnose_quote_update", numero="DE26000400", lines=lines, variant="x", confirm=True)


def test_diagnose_full_lines_variant():
    fake = FakeOxygen()
    fake.tables["GCPEDEV"][0]["DESIG"] = "TEST CLAUDE - essai"
    server = _server(fake)
    lines = [{"article_code": "INST-H", "quantity": 2, "designation": "Pose"}]
    call(server, "diagnose_quote_update", numero="DE26000400", lines=lines, variant="champs_complets", confirm=True)
    xml = fake.set_devis_payloads[0]
    assert "<GCPLDEV><IDENT></IDENT><NUMERO></NUMERO><GCPARTIC_IDENT>P2</GCPARTIC_IDENT>" in xml
    assert "<QTE_TRF>2.00</QTE_TRF>" in xml and "<PRIX>65.00</PRIX>" in xml


def test_creation_xml_unchanged_by_default():
    fake = FakeOxygen()
    server = _server(fake)
    preview = call(server, "preview_quote", client_code="MAIRIEX", title="x", lines=[{"article_code": "INST-H", "quantity": 1, "designation": "Pose"}])
    call(server, "create_quote", preview_id=preview["preview_id"], confirm=True)
    assert "<GCPLDEV><GCPARTIC_IDENT>" in fake.set_devis_payloads[0] and "<PRIX>" not in fake.set_devis_payloads[0]


def test_refusal_reported_as_failed_when_oxygen_does_nothing():
    fake = FakeOxygen()
    fake.ignore_refusal = True
    server = _server(fake)
    action = call(server, "prepare_quote_refusal", numero="DE26000400", motif_code="PRIX")
    done = call(server, "confirm_oxygen_action", action_id=action["action_id"], confirm=True)
    assert done["refuse"] is False and done["reponse_oxygene"]["WEBS_REFU"][0]["RESULTAT"][0]["MSG"] == "rien fait"


def test_client_update_starts_from_live_record():
    fake = FakeOxygen()
    fake.live_clients = True
    server = _server(fake)
    real_handler = fake.handler

    def stale(request):
        body = request.content.decode()
        if "<table>GCPCLI</table>" in body and fake.logged_in:
            from tests.fake_oxygen import _result, _xml_row
            fake.calls.append("GetTable")
            old = {**fake.tables["GCPCLI"][0], "SIRET": "ANCIEN"}
            return httpx.Response(200, text=_result("GetTable", "<NewDataSet>" + _xml_row("GCPCLI", old) + "</NewDataSet>"))
        return real_handler(request)

    fake.tables["GCPCLI"][0]["SIRET"] = "RECENT"
    fake.handler = stale
    server = _server(fake)
    action = call(server, "prepare_client_update", code="MAIRIEX", client_fields={"DESIG": "Nouveau nom"})
    call(server, "confirm_oxygen_action", action_id=action["action_id"], confirm=True)
    sent = [v for op, v in fake.writes if op == "SetClient"][0]
    assert "<SIRET>RECENT</SIRET>" in sent and "ANCIEN" not in sent


def _late_clients(fake, hidden_reads):
    """Simule un Oxygène qui n'affiche le nouveau client qu'après plusieurs lectures (réponse sans IDENT)."""
    from oxygen_mcp.client import OxygenClient
    state = {"left": hidden_reads}
    original = OxygenClient.get_table

    def get_table(self, table, filter_expr="", database="GESCOM"):
        rows = original(self, table, filter_expr, database)
        if table == "GCPCLI" and "DUPONTX" in filter_expr and rows and state["left"] > 0:
            state["left"] -= 1
            return []
        return rows
    return get_table


DUPONTX = dict(code="dupontx", name="DUPONT TEST", family_code="ADM", address="1 rue du Test", postal_code="00000",
             city="Testville", siret="00000000000018", vat_number="FR00 000000000")


def test_client_creation_waits_for_oxygen(tmp_path, monkeypatch):
    import oxygen_mcp.server as srv
    from oxygen_mcp.client import OxygenClient
    monkeypatch.setattr(srv, "READBACK_DELAYS_SECONDS", (0.001,) * 4)
    monkeypatch.setattr(srv, "find_values", lambda *a: [])  # réponse SetClient / SetAdresse sans IDENT
    fake = FakeOxygen()
    fake.live_clients = True
    monkeypatch.setattr(OxygenClient, "get_table", _late_clients(fake, 3))
    server = _server_with_dirs(fake, tmp_path)
    action = call(server, "prepare_client_creation", **DUPONTX)
    done = call(server, "confirm_oxygen_action", action_id=action["action_id"], confirm=True)
    assert done["cree"] and "attention" not in done
    rows = [c for c in fake.tables["GCPCLI"] if c["CODE"] == "DUPONTX"]
    assert len(rows) == 1 and rows[0]["CEE"] == "FR00000000000" and rows[0]["GCPADRF_IDENT"]


def test_client_creation_resumes_without_duplicate(tmp_path):
    fake = FakeOxygen()
    fake.live_clients = True
    fake.tables["GCPCLI"].append({"IDENT": "C9", "CODE": "DUPONTX", "DESIG": "DUPONT TEST", "SIRET": "00000000000018"})
    server = _server_with_dirs(fake, tmp_path)
    assert "existe déjà" in call(server, "prepare_client_creation", **{**DUPONTX, "siret": "1"})["erreur"]
    action = call(server, "prepare_client_creation", **DUPONTX)
    assert action["action"].startswith("Ajouter l'adresse")
    done = call(server, "confirm_oxygen_action", action_id=action["action_id"], confirm=True)
    rows = [c for c in fake.tables["GCPCLI"] if c["CODE"] == "DUPONTX"]
    assert len(rows) == 1 and rows[0]["GCPADRF_IDENT"] and "attention" not in done and done["cree"] is False
    assert "existe déjà" in call(server, "prepare_client_creation", **DUPONTX)["erreur"]


def test_client_creation_with_delivery_address_and_contact(tmp_path):
    fake = FakeOxygen()
    fake.live_clients = True
    server = _server_with_dirs(fake, tmp_path)
    assert "incomplète" in call(server, "prepare_client_creation", **DUPONTX, delivery_address_fields={"CP": "1"})["erreur"]
    action = call(server, "prepare_client_creation", **DUPONTX,
                  extra_address_fields={"REGION": "REGIONX", "TEL": "0102030405", "MOBILE": "06"},
                  delivery_address_fields={"NOM": "DEPOT", "ADRESSE": "2 rue du Depot", "CP": "00001", "VILLE": "DEPOTVILLE"},
                  contact={"NOM": "MARTIN", "PRENOM": "Jean"})
    done = call(server, "confirm_oxygen_action", action_id=action["action_id"], confirm=True)
    assert "attention" not in done and "attention_contact" not in done
    row = next(c for c in fake.tables["GCPCLI"] if c["CODE"] == "DUPONTX")
    adr = {a["IDENT"]: a for a in fake.tables["GCPADR"]}
    assert adr[row["GCPADRF_IDENT"]]["REGION"] == "REGIONX" and adr[row["GCPADRL_IDENT"]]["VILLE"] == "DEPOTVILLE"
    assert fake.tables["GCPCONTA"][0]["TIERS_IDENT"] == row["IDENT"]
