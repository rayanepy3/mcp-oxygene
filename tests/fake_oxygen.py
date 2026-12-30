"""Faux webservice Oxygène (httpx.MockTransport) pour tester sans toucher au vrai ERP."""

from __future__ import annotations

import re

import httpx

from oxygen_mcp.config import OxygenConfig

NS = "http://tempuri.org/"

WSDL = f"""<?xml version="1.0"?>
<wsdl:definitions targetNamespace="{NS}" xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:s="http://www.w3.org/2001/XMLSchema">
<wsdl:types><s:schema>
<s:element name="GetArticleTexte"><s:complexType><s:sequence><s:element name="IDENT" type="s:string"/></s:sequence></s:complexType></s:element>
<s:element name="GetClient"><s:complexType><s:sequence><s:element name="IDENT" type="s:string"/></s:sequence></s:complexType></s:element>
<s:element name="GetAdresse"><s:complexType><s:sequence><s:element name="IDENT" type="s:string"/></s:sequence></s:complexType></s:element>
<s:element name="SetTable"><s:complexType><s:sequence><s:element name="data" type="s:string"/></s:sequence></s:complexType></s:element>
<s:element name="ListeEtats"><s:complexType><s:sequence><s:element name="table" type="s:string"/><s:element name="mode" type="s:string"/></s:sequence></s:complexType></s:element>
</s:schema></wsdl:types>
<wsdl:portType>
<wsdl:operation name="SetClient"><wsdl:documentation>Crée ou modifie un client</wsdl:documentation></wsdl:operation>
<wsdl:operation name="Login"/><wsdl:operation name="LogoutImmediate"/><wsdl:operation name="GetTable"/>
<wsdl:operation name="GetPieceInfos"/><wsdl:operation name="GetTauxTVA"/><wsdl:operation name="GetParametresDossier"/>
<wsdl:operation name="GetArticleTexte"/><wsdl:operation name="SetDevis"/>
<wsdl:operation name="GetClient"/><wsdl:operation name="GetAdresse"/><wsdl:operation name="SetTable"/><wsdl:operation name="ListeEtats"/>
<wsdl:operation name="ImprimerPdfBegin"/><wsdl:operation name="ImprimerPdfEnd"/>
<wsdl:operation name="SetClient"/><wsdl:operation name="SetAdresse"/><wsdl:operation name="SetContactClient"/><wsdl:operation name="RefuseDevis"/>
<wsdl:operation name="ValideDocument"/><wsdl:operation name="TransformerDocument"/>
</wsdl:portType></wsdl:definitions>"""

CLIENTS = [
    {"IDENT": "C1", "CODE": "MAIRIEX", "DESIG": "Mairie de Xénia", "VILLE": "Strasbourg", "GCPADRF_IDENT": "A1",
     "GCPADRL_IDENT": "", "GCPREGM_IDENT": "R1", "MONNAIE_IDENT": "EUR"},
    {"IDENT": "C2", "CODE": "BOULANG", "DESIG": "Boulangerie Muller", "VILLE": "Colmar", "GCPADRF_IDENT": "A2",
     "GCPREGM_IDENT": "R1"},
]
ARTICLES = [
    {"IDENT": "P1", "CODE": "AP-WIFI6", "DESIG": "Borne Wi-Fi 6 Ubiquiti U6-Pro", "PUHT": "189,90", "GCPTVA_IDENT": "T20"},
    {"IDENT": "P2", "CODE": "INST-H", "DESIG": "Heure d'installation technicien", "PUHT": "65,00", "GCPTVA_IDENT": "T20"},
]
QUOTES = [
    {"IDENT": "D1", "NUMERO_DOC": "DE26000400", "DESIG": "Wi-Fi salle des fêtes", "DATE_CREATION": "2026-11-02T00:00:00+01:00",
     "GCPCLI_CODE": "MAIRIEX", "GCPCLI_DESIG": "Mairie de Xénia", "HT": "1234,50", "TTC": "1481,40", "VALIDEE": "0"},
]

INVOICES = [
    {"IDENT": "F1", "NUMERO_DOC": "FA26000100", "GCPCLI_CODE": "MAIRIEX", "HT": "800,00", "DATE_CREATION": "2026-10-01"},
    {"IDENT": "F2", "NUMERO_DOC": "FA26000101", "GCPCLI_CODE": "BOULANG", "HT": "120,00", "DATE_CREATION": "2026-10-03"},
]


def _xml_row(table: str, row: dict) -> str:
    return f"<{table}>" + "".join(f"<{k}>{v}</{k}>" for k, v in row.items()) + f"</{table}>"


def _result(op: str, inner: str) -> str:
    escaped = inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        '<?xml version="1.0"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        f'<{op}Response xmlns="{NS}"><{op}Result>{escaped}</{op}Result></{op}Response></soap:Body></soap:Envelope>'
    )


class FakeOxygen:
    def __init__(self, login_ok: bool = True):
        import copy

        self.tables = {
            "GCPCLI": copy.deepcopy(CLIENTS), "GCPARTIC": copy.deepcopy(ARTICLES), "GCPEDEV": copy.deepcopy(QUOTES),
            "GCPLDEV": [], "GCPEFAC": copy.deepcopy(INVOICES), "GCPECOM": [], "GCPEBL": [],
            "GCPADR": [{"IDENT": "A1", "COMPOSANT": "GCPCLI", "COMPOSANT_IDENT": "C1", "ADRESSE": "1 place", "CP": "67000", "VILLE": "STRASBOURG"}],
            "GCPREFUS": [{"IDENT": "1", "CODE": "PRIX", "DESIG": "TARIFS OFFRE CONCURRENTE MOINS CHERE"},
                         {"IDENT": "4", "CODE": "PLUSBESOIN", "DESIG": "PLUS BESOIN"}],
            "GCPFCLT": [{"IDENT": "1", "CODE": "ADM", "DESIG": "Administration"}, {"IDENT": "2", "CODE": "SOCIETE", "DESIG": "Société"}],
            "GCPREGM": [{"IDENT": "R1", "DESIG": "Virement 30 jours"}],
        }
        self.writes: list[tuple[str, str]] = []
        self.login_ok = login_ok
        self.calls: list[str] = []
        self.set_devis_payloads: list[str] = []
        self.logged_in = False
        self.pdf_polls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=WSDL)
        body = request.content.decode()
        op = re.search(r"<soap:Body><(\w+)", body).group(1)
        self.calls.append(op)

        def param(name: str) -> str:
            m = re.search(rf"<{name}>([\s\S]*?)</{name}>", body)
            return (m.group(1) if m else "").replace("&apos;", "'").replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")

        if op == "Login":
            self.logged_in = self.login_ok
            return httpx.Response(200, text=_result(op, "<Result>OK</Result>" if self.login_ok else "<Result>E_BADLOGIN</Result>"))
        if op == "LogoutImmediate":
            self.logged_in = False
            return httpx.Response(200, text=_result(op, "<Result>OK</Result>"))
        if not self.logged_in:
            return httpx.Response(200, text=_result(op, "<Result>E_NOTIDENTIFIED</Result>"))
        if op == "GetTable":
            table, flt = param("table"), param("filter")
            if table not in self.tables:
                return httpx.Response(500, text="<soap:Envelope><soap:Body><soap:Fault><faultcode>soap:Server</faultcode>"
                                                "<faultstring>Table inconnue</faultstring></soap:Fault></soap:Body></soap:Envelope>")
            source = self.tables[table]
            m = re.match(r"(\w+)='(.*)'$", flt)
            rows = [r for r in source if r.get(m.group(1)) == m.group(2)] if m else source
            return httpx.Response(200, text=_result(op, "<NewDataSet>" + "".join(_xml_row(table, r) for r in rows) + "</NewDataSet>"))
        if op == "GetTauxTVA":
            return httpx.Response(200, text=_result(op, "<NewDataSet><WEBS_TXTVA><TAUX>20,00</TAUX></WEBS_TXTVA></NewDataSet>"))
        if op == "GetParametresDossier":
            return httpx.Response(200, text=_result(op, "<NewDataSet><WEBS_PARA><DEVIS_VALIDITE>30</DEVIS_VALIDITE>"
                                                        "<PENRETARD>3 fois le taux légal</PENRETARD></WEBS_PARA></NewDataSet>"))
        if op == "GetArticleTexte":
            text = "Point d'accès Wi-Fi 6 double bande, PoE, montage plafond, gestion centralisée UniFi incluse" if param("IDENT") == "P1" else ""
            return httpx.Response(200, text=_result(op, text))
        if op == "SetDevis":
            self.set_devis_payloads.append(param("value"))
            return httpx.Response(200, text=_result(op, "<NewDataSet><GCPEDEV><IDENT>D99</IDENT><NUMERO_DOC>DE26000500</NUMERO_DOC></GCPEDEV></NewDataSet>"))
        if op in {"SetClient", "SetAdresse", "SetContactClient"}:
            value = param("value")
            self.writes.append((op, value))
            table = {"SetClient": "GCPCLI", "SetAdresse": "GCPADR", "SetContactClient": "GCPCONTA"}[op]
            record = dict(re.findall(r"<(\w+)>([^<]*)</\1>", value))
            if "<VILLE>REFUSE</VILLE>" in value:
                return httpx.Response(200, text=_result(op, "<NewDataSet><WEBS_ADR><RESULTAT><LIB>NOK</LIB><MSG>Ville refusée</MSG></RESULTAT></WEBS_ADR></NewDataSet>"))
            rows = self.tables.setdefault(table, [])
            existing = next((r for r in rows if record.get("IDENT") and r.get("IDENT") == record["IDENT"]), None)
            if existing:
                existing.update(record)
            else:
                record["IDENT"] = f"N{len(rows) + 1}"
                rows.append(record)
            return httpx.Response(200, text=_result(op, f"<NewDataSet><{table}><IDENT>{record['IDENT']}</IDENT></{table}></NewDataSet>"))
        if op in {"RefuseDevis", "ValideDocument", "TransformerDocument"}:
            self.writes.append((op, body))
            quote = next(q for q in self.tables["GCPEDEV"] if q["IDENT"] == param("IDENT"))
            if op == "RefuseDevis":
                if getattr(self, "ignore_refusal", False):
                    return httpx.Response(200, text=_result(op, "<NewDataSet><WEBS_REFU><RESULTAT><LIB>OK</LIB><MSG>rien fait</MSG></RESULTAT></WEBS_REFU></NewDataSet>"))
                quote["GCPREFUS_IDENT"] = param("IDENT_REFUS")
                quote["VALIDEE"] = "2"
            elif op == "ValideDocument":
                quote["VALIDEE"] = "1"
            else:
                dest = self.tables[param("tabledest")]
                new_ident = f"T{len(dest) + 1}"
                dest.append({"IDENT": new_ident, "NUMERO_DOC": "FA26000999", "GCPCLI_IDENT": "C1", "HT": quote["HT"]})
                self.transform_date = param("date")
                return httpx.Response(200, text=_result(op, "<NewDataSet><GCPEDEV><RESULTAT><LIB>OK</LIB>"
                                                            f"<IDENT>{new_ident}</IDENT><MSG>transformation ok</MSG></RESULTAT></GCPEDEV></NewDataSet>"))
            return httpx.Response(200, text=_result(op, "<Result>OK</Result>"))
        if op == "GetClient" and getattr(self, "live_clients", False):
            row = next((r for r in self.tables["GCPCLI"] if r["IDENT"] == param("IDENT")), {})
            return httpx.Response(200, text=_result(op, "<NewDataSet>" + _xml_row("WEBS_CLI", row) + "</NewDataSet>"))
        if op == "GetAdresse":
            row = next((r for r in self.tables["GCPADR"] if r["IDENT"] == param("IDENT")), {})
            return httpx.Response(200, text=_result(op, "<NewDataSet>" + _xml_row("WEBS_ADR", row) + "</NewDataSet>"))
        if op == "GetPieceInfos" and param("table") in {"GCPECOM", "GCPEBL", "GCPEFAC"}:
            row = next((r for r in self.tables[param("table")] if r["IDENT"] == param("IDENT")), None)
            return httpx.Response(200, text=_result(op, "<NewDataSet>" + (_xml_row(param("table"), row) if row else "") + "</NewDataSet>"))
        if op == "GetClient":
            return httpx.Response(200, text=_result(op, '<NewDataSet><xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>'
                                                        "<GCPCLI><IDENT>C1</IDENT><CODE>MAIRIEX</CODE><GCPADR><VILLE>Strasbourg</VILLE></GCPADR></GCPCLI></NewDataSet>"))
        if op == "ListeEtats":
            return httpx.Response(200, text=_result(op, "<NewDataSet><ETATS><NOM>Devis standard</NOM><FICHIER>devis.rpt</FICHIER></ETATS></NewDataSet>"))
        if op == "ImprimerPdfBegin":
            self.pdf_request = (param("table"), param("pathetat"), param("IDENT"))
            return httpx.Response(200, text=_result(op, "TOKEN42"))
        if op == "ImprimerPdfEnd":
            self.pdf_polls += 1
            import base64
            body_text = "EN_COURS" if self.pdf_polls < 2 else base64.b64encode(b"%PDF-1.4 faux pdf").decode()
            return httpx.Response(200, text=_result(op, body_text))
        if op == "GetPieceInfos" and param("IDENT") == "D1":
            rows = [
                ("GCPEDEV", {"IDENT": "D1", "NUMERO_DOC": "DE26000400", "DESIG": self.tables["GCPEDEV"][0].get("DESIG", ""),
                             "GCPCLI_CODE": "MAIRIEX", "HT": "1234,50", "VALIDEE": self.tables["GCPEDEV"][0].get("VALIDEE", "0"),
                             "GCPREFUS_IDENT": self.tables["GCPEDEV"][0].get("GCPREFUS_IDENT", "")}),
                ("GCPLDEV", {"NUMERO": "1", "GCPARTIC_CODE": "", "DESIG": "1 - MATÉRIEL"}),
                ("GCPLDEV", {"NUMERO": "2", "GCPARTIC_CODE": "AP-WIFI6", "DESIG": "Borne Wi-Fi 6 Ubiquiti U6-Pro\nPoE, plafond",
                             "QTE": "4,00", "PUHT": "175,00", "TAUX_REMISE": "10,00", "HT": "630,00", "INFO1": "U6-PRO"}),
                ("GCPLDEV", {"NUMERO": "3", "GCPARTIC_CODE": "", "DESIG": "Garantie 2 ans"}),
                ("GCPLDEV", {"NUMERO": "4", "GCPARTIC_CODE": "INST-H", "DESIG": "Heure d'installation technicien",
                             "QTE": "6,00", "PUHT": "65,00", "TAUX_REMISE": "0,00", "HT": "390,00"}),
            ]
            return httpx.Response(200, text=_result(op, "<NewDataSet>" + "".join(_xml_row(t, r) for t, r in rows) + "</NewDataSet>"))
        if op == "GetPieceInfos":
            return httpx.Response(200, text=_result(op, "<NewDataSet>" + _xml_row("GCPEDEV", {"IDENT": "D99", "NUMERO_DOC": "DE26000500", "HT": "509,80", "TVA": "101,96", "TTC": "611,76"})
                                                        + _xml_row("GCPLDEV", {"GCPARTIC_CODE": "AP-WIFI6", "DESIG": "x", "QTE": "2,00", "PUHT": "189,90", "HT": "379,80"}) + "</NewDataSet>"))
        return httpx.Response(500, text="unknown op")


def make_config(**overrides) -> OxygenConfig:
    values = dict(
        service_url="https://oxygene.test/ws.asmx",
        wsdl_url="https://oxygene.test/ws.asmx?WSDL",
        folder="DEMO",
        username="claude",
        password="secret",
        write_enabled=True,
    )
    values.update(overrides)
    return OxygenConfig(**values)
