"""Serveur MCP Oxygène : clients, articles, devis existants et création de devis."""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from oxygen_mcp.client import OxygenClient, OxygenWriteDisabledError
from oxygen_mcp.config import OxygenConfig
from oxygen_mcp.quote import (
    DraftLine,
    QuotePreview,
    build_preview,
    build_quote_xml,
    parse_piece,
    parse_set_devis_response,
    quote_to_template,
    resolve_customer,
)
from oxygen_mcp.soap import OxygenError, Row, check_read_filter, check_table_name, parse_number
from oxygen_mcp.text import normalize_search

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

PREVIEW_TTL_SECONDS = 60 * 60

INSTRUCTIONS = """\
Connecteur vers l'ERP Oxygène de Memsoft (clients, articles, devis).

Pour préparer un devis à partir d'un besoin client :
1. search_clients pour trouver le client (code client Oxygène).
2. list_quotes / search_quote_lines / get_quote pour s'inspirer des devis existants comparables
   (articles utilisés, quantités, prix pratiqués, textes).
3. search_articles / get_article pour choisir les articles du catalogue et vérifier leurs prix.
4. preview_quote pour calculer le devis : rien n'est écrit dans Oxygène à cette étape.
5. Montrer l'aperçu complet à l'utilisateur (client, objet, chaque ligne, totaux, avertissements)
   et attendre sa validation explicite.
6. Seulement après cette validation : create_quote(preview_id, confirm=True).
Ne jamais appeler create_quote sans accord explicite de l'utilisateur sur l'aperçu exact.
Ne jamais inventer un code article : utiliser uniquement des codes trouvés dans Oxygène.

Pour dupliquer, corriger ou repartir d'un devis existant (modèle) :
1. quote_as_template(numero) donne client, objet et lignes du devis dans le format de preview_quote.
2. Appliquer les changements demandés (autre client, objet, lignes ajoutées / retirées, quantités, prix, remises).
3. preview_quote avec ces lignes, validation de l'utilisateur, puis create_quote.
Le devis d'origine n'est jamais modifié : la version corrigée est un nouveau devis, avec un nouveau numéro.
Le dire à l'utilisateur.

Questions sur les commandes, factures, livraisons, stock ou l'historique d'un client : read_oxygen_table
(lecture seule). list_oxygen_operations montre ce que le webservice Oxygène de ce serveur sait faire,
et oxygen_read appelle n'importe laquelle de ses opérations de lecture (Get…, ListeEtats).

PDF d'un devis : export_quote_pdf. Il enregistre le PDF sur le poste et renvoie son chemin.
"""


def _day(value: str | None) -> str | None:
    value = (value or "").strip()
    return value[:10] if value else None


def _num(value: str | None) -> float | None:
    return parse_number(value)


def _client_summary(row: Row) -> dict:
    return {
        "code": row.get("CODE"),
        "nom": row.get("DESIG"),
        "ville": row.get("VILLE") or None,
        "siret": row.get("SIRET") or None,
        "ident": row.get("IDENT"),
    }


def _article_summary(row: Row) -> dict:
    return {
        "code": row.get("CODE"),
        "designation": row.get("DESIG"),
        "prix_ht": _num(row.get("PUHT")),
        "unite": row.get("UNITE") or row.get("GCPUNITE_CODE") or None,
        "famille": row.get("GCPFAM_CODE") or row.get("FAMILLE") or None,
        "en_sommeil": (row.get("SOMMEIL") or "").strip() in {"1", "O", "True", "true"} or None,
    }


def _quote_summary(row: Row) -> dict:
    return {
        "numero": row.get("NUMERO_DOC"),
        "date": _day(row.get("DATE_CREATION")),
        "client_code": row.get("GCPCLI_CODE"),
        "client": row.get("GCPCLI_DESIG"),
        "objet": row.get("DESIG"),
        "total_ht": _num(row.get("HT") or row.get("MTNT_HT")),
        "total_ttc": _num(row.get("TTC") or row.get("MTNT_TTC")),
        "valide": row.get("VALIDEE") or None,
        "avancement": row.get("AVANCEMENT") or None,
        "ident": row.get("IDENT"),
    }


def _line_summary(row: Row) -> dict:
    code = (row.get("GCPARTIC_CODE") or "").strip()
    return {
        "type": "article" if code else "commentaire",
        "code_article": code or None,
        "texte": row.get("DESIG"),
        "quantite": _num(row.get("QTE")) if code else None,
        "prix_unitaire_ht": _num(row.get("PUHT")) if code else None,
        "total_ht": _num(row.get("HT")) if code else None,
        **({"remise_pct": _num(row.get("TAUX_REMISE"))} if code and _num(row.get("TAUX_REMISE")) else {}),
    }


class QuoteLineInput(BaseModel):
    article_code: str = Field(description="Code article Oxygène exact (trouvé avec search_articles).")
    quantity: float = Field(gt=0, description="Quantité.")
    unit_price_ht: float | None = Field(
        default=None, ge=0, description="Prix unitaire HT. Laisser vide pour le prix catalogue Oxygène."
    )
    description: str | None = Field(
        default=None,
        description="Texte détaillé de la ligne (sans répéter la désignation). Vide = texte long de l'article dans Oxygène.",
    )
    comments_after: list[str] = Field(
        default_factory=list, description="Lignes commentaire à ajouter juste après cet article."
    )
    supplier_reference: str | None = Field(default=None, description="Référence fournisseur (optionnelle).")
    designation: str | None = Field(
        default=None,
        description="Désignation à afficher à la place de celle du catalogue (utile pour les articles génériques "
        "comme ZDIVERSAUTRES ou PRESTAPRO). Vide = désignation de l'article dans Oxygène.",
    )
    comments_before: list[str] = Field(
        default_factory=list,
        description="Lignes commentaire à placer juste avant cet article (ex. titre de section « 1 - MATÉRIEL », « OPTION 1 »).",
    )
    discount_pct: float = Field(
        default=0, ge=0, lt=100, description="Remise en % sur cette ligne (0 = pas de remise)."
    )


@dataclass
class StoredPreview:
    expires_at: float
    preview: QuotePreview
    xml: str


def create_server(config: OxygenConfig | None = None, client: OxygenClient | None = None) -> FastMCP:
    config = config or OxygenConfig.from_env()
    client = client or OxygenClient(config)
    previews: dict[str, StoredPreview] = {}
    mcp = FastMCP("oxygen", instructions=INSTRUCTIONS)

    def run(action) -> Any:
        try:
            with client.session():
                return action()
        except (OxygenError, OxygenWriteDisabledError, ValueError) as exc:
            return {"erreur": str(exc)}

    @mcp.tool()
    def oxygen_test_connection() -> dict:
        """Vérifie que le connecteur arrive à se connecter au webservice Oxygène."""
        return run(client.test_connection)

    @mcp.tool()
    def list_oxygen_operations(search: str | None = None) -> Any:
        """Liste les opérations du webservice Oxygène de ce serveur, avec leurs paramètres.

        Sert à savoir ce qu'Oxygène permet en plus (fiche client, commandes, factures, PDF…).
        search : mot à chercher dans le nom de l'opération (ex. « client », « facture », « pdf »).
        """
        def action():
            operations = client.list_operations()
            if search:
                needle = normalize_search(search)
                operations = [o for o in operations if needle in normalize_search(o["operation"])]
            return {"nombre": len(operations), "operations": operations}
        return run(action)

    @mcp.tool()
    def read_oxygen_table(
        table: str,
        filter: str = "",
        fields: list[str] | None = None,
        limit: int = 50,
        database: str = "GESCOM",
    ) -> Any:
        """Lecture seule d'une table Oxygène (commandes, factures, livraisons, stock, historique client…).

        table : nom de la table Oxygène. Tables connues : GCPCLI (clients), GCPARTIC (articles),
        GCPEDEV / GCPLDEV (entêtes / lignes de devis). Les autres pièces suivent le même principe
        (GCPE… pour l'entête, GCPL… pour les lignes) : essayer le nom, une table inconnue renvoie une erreur.
        filter : condition de lecture, ex. GCPCLI_CODE='MAIRIEX' (fortement conseillé sur les grosses tables).
        fields : colonnes à garder (vide = toutes). limit : 200 lignes au plus.
        Rien n'est jamais modifié dans Oxygène par cet outil.
        """
        def action():
            rows = client.get_table(check_table_name(table), check_read_filter(filter), check_table_name(database))
            total = len(rows)
            rows = rows[: max(1, min(200, limit))]
            if fields:
                wanted = {f.strip().upper() for f in fields if f.strip()}
                rows = [{k: v for k, v in r.items() if k.upper() in wanted} for r in rows]
            return {"table": table, "lignes_trouvees": total, "lignes_renvoyees": len(rows), "lignes": rows}
        return run(action)

    @mcp.tool()
    def oxygen_read(operation: str, parameters: dict[str, str] | None = None) -> Any:
        """Appelle une opération de LECTURE du webservice Oxygène et renvoie ses données.

        Seules les opérations Get… et ListeEtats sont permises (rien n'est modifié dans Oxygène).
        Exemples : GetClient {"IDENT": "…"}, GetTableSchema {"Base": "GESCOM", "Table": "GCPCLI"},
        GetLiensPieces {"table": "GCPEDEV", "IDENT": "…"}, GetMotifRefus {"IDENT": ""}.
        Voir list_oxygen_operations pour les noms et paramètres.
        """
        def action():
            result = client.read_operation(operation, dict(parameters or {}))
            text = json.dumps(result, ensure_ascii=False)
            if len(text) > 60_000:
                return {"tronque": True, "taille": len(text), "debut": text[:60_000]}
            return result
        return run(action)

    @mcp.tool()
    def list_print_templates(table: str = "GCPEDEV", mode: str = "PIECE") -> Any:
        """Modèles d'impression (états) disponibles dans Oxygène pour une table (GCPEDEV = devis)."""
        return run(lambda: client.print_templates(check_table_name(table), mode))

    @mcp.tool()
    def export_quote_pdf(numero: str, template: str | None = None) -> Any:
        """Exporte un devis Oxygène en PDF et l'enregistre sur ce poste. Ne modifie rien dans Oxygène.

        template : modèle d'impression (valeur donnée par list_print_templates). Vide = modèle réglé dans
        OXYGEN_QUOTE_PDF_TEMPLATE ; s'il n'y en a pas, la liste des modèles est renvoyée pour en choisir un.
        """
        def action():
            row = client.find_one("GCPEDEV", "NUMERO_DOC", numero)
            if not row:
                return {"erreur": f"Aucun devis Oxygène avec le numéro {numero}."}
            chosen = (template or "").strip() or config.quote_pdf_template
            if not chosen:
                return {
                    "a_faire": "Choisir un modèle d'impression dans cette liste et relancer export_quote_pdf avec template.",
                    "modeles": client.print_templates("GCPEDEV", "PIECE"),
                }
            data = client.export_pdf("GCPEDEV", row.get("IDENT", ""), chosen)
            folder = config.pdf_directory
            folder.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^\w.-]+", "_", f"Devis {row.get('NUMERO_DOC', numero)} {row.get('GCPCLI_DESIG', '')}".strip()).strip("_")
            path = folder / f"{safe}.pdf"
            path.write_bytes(data)
            return {"pdf": str(path), "taille_octets": len(data), "devis": row.get("NUMERO_DOC"), "modele": chosen}
        return run(action)

    @mcp.tool()
    def search_clients(query: str, limit: int = 20) -> Any:
        """Cherche des clients Oxygène par nom, code, SIRET ou ville (insensible à la casse et aux accents)."""
        return run(lambda: [_client_summary(r) for r in client.search_customers(query, limit)])

    @mcp.tool()
    def get_client(code: str) -> Any:
        """Fiche d'un client Oxygène (par code client) et ses derniers devis."""
        def action():
            row = client.find_one("GCPCLI", "CODE", code)
            if not row:
                return {"erreur": f"Aucun client Oxygène avec le code {code}."}
            quotes = sorted(client.quote_headers(code), key=lambda r: r.get("DATE_CREATION", ""), reverse=True)
            fields = ("CODE", "DESIG", "ADRESSE", "ADRESSE2", "CP", "VILLE", "TEL", "EMAIL", "SIRET",
                      "GCPADRF_IDENT", "GCPREGM_IDENT", "MONNAIE_IDENT", "IDENT")
            return {
                "client": {k: row.get(k) for k in fields if row.get(k)},
                "derniers_devis": [_quote_summary(q) for q in quotes[:10]],
            }
        return run(action)

    @mcp.tool()
    def search_articles(query: str, limit: int = 30) -> Any:
        """Cherche des articles du catalogue Oxygène par code ou désignation (plusieurs mots possibles)."""
        return run(lambda: [_article_summary(r) for r in client.search_articles(query, limit)])

    @mcp.tool()
    def get_article(code: str, include_long_text: bool = True) -> Any:
        """Détail d'un article Oxygène (prix, TVA, texte descriptif long)."""
        def action():
            row = client.find_one("GCPARTIC", "CODE", code)
            if not row:
                return {"erreur": f"Aucun article Oxygène avec le code {code}."}
            result = _article_summary(row)
            vat_ident = (row.get("GCPTVA_IDENT") or "").strip()
            if vat_ident:
                try:
                    result["tva_pct"] = client.get_vat_rate(vat_ident)
                except Exception:
                    result["tva_pct"] = None
            if include_long_text:
                result["texte_long"] = client.get_article_long_text(row.get("IDENT"), row.get("CODE"))
            return result
        return run(action)

    @mcp.tool()
    def list_quotes(
        client_code: str | None = None,
        search: str | None = None,
        since: str | None = None,
        limit: int = 20,
    ) -> Any:
        """Liste les devis Oxygène, du plus récent au plus ancien.

        client_code : code client Oxygène. search : mots à chercher dans l'objet du devis ou le nom du client.
        since : date minimale AAAA-MM-JJ.
        """
        def action():
            rows = client.quote_headers(client_code)
            if since:
                rows = [r for r in rows if (_day(r.get("DATE_CREATION")) or "") >= since]
            if search:
                tokens = normalize_search(search).split()
                rows = [
                    r for r in rows
                    if all(t in normalize_search(f"{r.get('DESIG', '')} {r.get('GCPCLI_DESIG', '')} {r.get('NUMERO_DOC', '')}") for t in tokens)
                ]
            rows = sorted(rows, key=lambda r: r.get("DATE_CREATION", ""), reverse=True)
            return [_quote_summary(r) for r in rows[: max(1, min(200, limit))]]
        return run(action)

    @mcp.tool()
    def get_quote(numero: str | None = None, ident: str | None = None) -> Any:
        """Contenu complet d'un devis Oxygène (entête + lignes), par numéro de devis ou IDENT."""
        def action():
            target = (ident or "").strip()
            if not target:
                if not numero:
                    return {"erreur": "Indique le numéro du devis (ou son IDENT)."}
                row = client.find_one("GCPEDEV", "NUMERO_DOC", numero)
                if not row:
                    return {"erreur": f"Aucun devis Oxygène avec le numéro {numero}."}
                target = row.get("IDENT", "")
            header, lines = parse_piece(client.get_piece(target))
            return {"devis": _quote_summary(header), "lignes": [_line_summary(l) for l in lines]}
        return run(action)

    @mcp.tool()
    def quote_as_template(numero: str | None = None, ident: str | None = None) -> Any:
        """Reprend un devis Oxygène existant pour le dupliquer, le corriger ou s'en servir de modèle.

        Renvoie client_code, title et lines dans le format exact de preview_quote (articles, quantités, prix,
        remises, désignations, textes et commentaires). Modifier ce qui doit l'être puis appeler preview_quote.
        Rien n'est écrit : le devis d'origine reste tel quel, et la nouvelle version aura un nouveau numéro.
        """
        def action():
            target = (ident or "").strip()
            if not target:
                if not numero:
                    return {"erreur": "Indique le numéro du devis (ou son IDENT)."}
                row = client.find_one("GCPEDEV", "NUMERO_DOC", numero)
                if not row:
                    return {"erreur": f"Aucun devis Oxygène avec le numéro {numero}."}
                target = row.get("IDENT", "")
            header, lines = parse_piece(client.get_piece(target))
            return quote_to_template(header, lines)
        return run(action)

    @mcp.tool()
    def search_quote_lines(keywords: str, limit: int = 30) -> Any:
        """Cherche des lignes de devis existants contenant ces mots (désignation ou code article).

        Utile pour retrouver comment un produit ou une prestation a déjà été chiffré.
        """
        def action():
            tokens = [t for t in keywords.split() if t]
            if not tokens:
                return []
            clauses = " AND ".join(
                f"(DESIG LIKE '%{t.replace(chr(39), chr(39) * 2)}%' OR GCPARTIC_CODE LIKE '%{t.replace(chr(39), chr(39) * 2)}%')"
                for t in tokens
            )
            rows = client.get_table("GCPLDEV", clauses)
            # Le champ qui relie une ligne à son devis varie selon les dossiers : on rattache la ligne
            # au devis dont l'IDENT apparaît dans l'un de ses champs (hors IDENT propre de la ligne).
            quotes_by_ident: dict[str, Row] = {}
            try:
                for header in client.quote_headers():
                    ident = (header.get("IDENT") or "").strip()
                    if ident:
                        quotes_by_ident[ident] = header
            except Exception:
                pass
            ignored = {"IDENT", "GCPARTIC_IDENT", "GCPTVA_IDENT", "GCPDEPOT_IDENT"}
            rows = sorted(rows, key=lambda r: r.get("DATE_CREATION", ""), reverse=True)
            results = []
            for row in rows[: max(1, min(200, limit))]:
                item = _line_summary(row)
                item["date"] = _day(row.get("DATE_CREATION"))
                header = next(
                    (quotes_by_ident[v.strip()] for k, v in row.items()
                     if k.upper() not in ignored and v and v.strip() in quotes_by_ident),
                    None,
                )
                item["devis"] = (
                    {"numero": header.get("NUMERO_DOC"), "client": header.get("GCPCLI_DESIG"), "objet": header.get("DESIG")}
                    if header else None
                )
                results.append(item)
            return results
        return run(action)

    @mcp.tool()
    def preview_quote(client_code: str, title: str, lines: list[QuoteLineInput]) -> Any:
        """Calcule un devis Oxygène SANS rien écrire : articles, textes, prix, TVA et totaux.

        Retourne un preview_id à passer à create_quote une fois que l'utilisateur a validé l'aperçu.
        title : objet du devis (ex. « Installation Wi-Fi - Mairie de X »).
        """
        def action():
            customer_row = client.find_one("GCPCLI", "CODE", client_code)
            if not customer_row:
                return {"erreur": f"Aucun client Oxygène avec le code {client_code}."}
            customer = resolve_customer(customer_row)
            folder = client.get_folder_parameters()
            vat_rates: dict[str, float] = {}
            drafts: list[DraftLine] = []
            for line in lines:
                article = client.find_one("GCPARTIC", "CODE", line.article_code)
                if not article:
                    raise ValueError(f"Article Oxygène introuvable pour le code {line.article_code}.")
                vat_ident = (article.get("GCPTVA_IDENT") or "").strip()
                if not vat_ident:
                    raise ValueError(f"L'article {line.article_code} n'a pas de TVA (GCPTVA_IDENT) dans Oxygène.")
                if vat_ident not in vat_rates:
                    vat_rates[vat_ident] = client.get_vat_rate(vat_ident)
                description = (line.description or "").strip() or None
                if description is None and not (line.designation or "").strip():
                    try:
                        description = client.get_article_long_text(article.get("IDENT"), article.get("CODE"))
                    except Exception:
                        description = None
                drafts.append(DraftLine(
                    article=article,
                    quantity=line.quantity,
                    vat_rate=vat_rates[vat_ident],
                    unit_price=line.unit_price_ht,
                    description=description,
                    comments_after=list(line.comments_after),
                    supplier_reference=line.supplier_reference,
                    designation=line.designation,
                    comments_before=list(line.comments_before),
                    discount_pct=line.discount_pct,
                ))
            preview = build_preview(
                title=title,
                customer=customer,
                lines=drafts,
                folder_parameters=folder,
                fallback_validity_days=config.quote_validity_days,
                default_depot_ident=config.default_depot_ident,
            )
            xml = build_quote_xml(preview)
            now = time.time()
            for key in [k for k, v in previews.items() if v.expires_at < now]:
                previews.pop(key, None)
            preview_id = secrets.token_hex(6)
            previews[preview_id] = StoredPreview(now + PREVIEW_TTL_SECONDS, preview, xml)
            result = preview.summary()
            result["preview_id"] = preview_id
            result["creation_autorisee"] = config.write_enabled
            result["a_faire"] = (
                "Montrer cet aperçu à l'utilisateur et attendre sa validation explicite avant create_quote."
            )
            return result
        return run(action)

    @mcp.tool()
    def create_quote(preview_id: str, confirm: bool = False) -> Any:
        """Crée réellement dans Oxygène le devis d'un aperçu (preview_quote) validé par l'utilisateur.

        confirm doit valoir True, et seulement après accord explicite de l'utilisateur sur l'aperçu.
        """
        stored = previews.get(preview_id)
        if not stored or stored.expires_at < time.time():
            return {"erreur": "Aperçu introuvable ou expiré : relance preview_quote."}
        if not confirm:
            return {"erreur": "Création non confirmée. Passe confirm=True après validation de l'aperçu par l'utilisateur."}

        if not config.write_enabled:
            return {"erreur": (
                "La création de devis dans Oxygène est désactivée. Mets OXYGEN_MCP_WRITE_ENABLED=true "
                "dans le fichier .env du connecteur pour l'autoriser."
            )}

        def action():
            # Un aperçu ne sert qu'une fois : même en cas d'erreur réseau ambiguë, on ne risque pas un doublon.
            previews.pop(preview_id, None)
            response = client.set_devis(stored.xml)
            created = parse_set_devis_response(response)
            result: dict[str, Any] = {
                "cree": True,
                "numero": created.number,
                "ident": created.ident,
                "client": stored.preview.customer.designation,
                "objet": stored.preview.title,
            }
            try:
                header, lines = parse_piece(client.get_piece(created.ident))
                control = {
                    "total_ht": _num(header.get("HT")),
                    "total_tva": _num(header.get("TVA")),
                    "total_ttc": _num(header.get("TTC")),
                    "nombre_de_lignes": len(lines),
                }
                expected = {
                    "total_ht": stored.preview.amount_excl_tax,
                    "total_tva": stored.preview.tax_amount,
                    "total_ttc": stored.preview.amount_incl_tax,
                }
                gaps = {
                    k: {"apercu": v, "oxygene": control[k]}
                    for k, v in expected.items()
                    if control[k] is not None and abs(control[k] - v) > 0.01
                }
                if gaps:
                    control["ecarts_avec_l_apercu"] = gaps
                    control["a_faire"] = (
                        "Les totaux recalculés par Oxygène diffèrent de l'aperçu : prévenir l'utilisateur "
                        "et lui demander de vérifier le devis dans Oxygène. Ne pas le recréer."
                    )
                result["controle_oxygene"] = control
            except Exception as exc:
                result["controle_oxygene"] = f"Relecture impossible ({exc}). Le devis est créé : ne pas le recréer."
            return result
        return run(action)

    return mcp


def main() -> None:
    server = create_server()
    server.run()


if __name__ == "__main__":
    main()
