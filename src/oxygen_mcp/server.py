"""Serveur MCP Oxygène : clients, articles, devis existants et création de devis."""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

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
    to_oxygen_datetime,
    today_paris,
)
from oxygen_mcp.soap import (
    OxygenError,
    Row,
    check_read_filter,
    check_table_name,
    filter_literal,
    find_values,
    first_row,
    parse_number,
    record_xml,
    xml_to_records,
)
from oxygen_mcp.text import normalize_search

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

PREVIEW_TTL_SECONDS = 60 * 60
# Constaté : GetTable peut ne montrer un nouveau client que plusieurs secondes après SetClient.
READBACK_DELAYS_SECONDS = (1, 2, 3, 5, 5, 10)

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

Modifier un devis existant (même numéro) : quote_as_template, appliquer les changements, preview_quote_update,
montrer l'avant / après à l'utilisateur, puis apply_quote_update(preview_id, confirm=True) après son accord.
Chapitres : le champ chapter d'une ligne crée le titre et le total de chapitre Oxygène.

Fiche client, refus / acceptation d'un devis, transformation en commande, BL ou facture :
1. l'outil prepare_… correspondant décrit exactement ce qui sera fait (rien n'est écrit) ;
2. montrer ce résumé à l'utilisateur et attendre son accord explicite ;
3. confirm_oxygen_action(action_id, confirm=True).
Une facture et une validation définitive ne peuvent pas être annulées : le rappeler avant de demander l'accord.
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
        default=0, ge=0, le=100, description="Remise en % sur cette ligne (0 = pas de remise, 100 = offert)."
    )
    chapter: str | None = Field(
        default=None,
        description="Chapitre Oxygène de la ligne (ex. « MATERIEL ET INSTALLATION », « ABONNEMENT MENSUEL ») : "
        "le titre et le total du chapitre sont ajoutés automatiquement. Les lignes d'un même chapitre se suivent.",
    )


@dataclass
class StoredPreview:
    expires_at: float
    preview: QuotePreview
    xml: str
    update_of: Row | None = None  # entête du devis modifié (None = nouveau devis)
    original_xml: str = ""


@dataclass
class StoredAction:
    expires_at: float
    summary: dict
    execute: Callable[[], dict]


PIECE_TABLES = {"devis": "GCPEDEV", "commande": "GCPECOM", "bl": "GCPEBL", "facture": "GCPEFAC"}
PROTECTED_FIELDS = {"IDENT", "CODE", "DATE_CREATION", "HEURE_CREATION", "DATE_MAJ", "HEURE_MAJ", "USER_MAJ",
                    "CPT_MAJ", "COMPOSANT", "COMPOSANT_IDENT"}


def create_server(config: OxygenConfig | None = None, client: OxygenClient | None = None) -> FastMCP:
    config = config or OxygenConfig.from_env()
    client = client or OxygenClient(config)
    previews: dict[str, StoredPreview] = {}
    actions: dict[str, StoredAction] = {}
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

        table : nom de la table Oxygène. Tables connues : GCPCLI (clients), GCPADR (adresses), GCPCONTA (contacts),
        GCPARTIC (articles), GCPFCLT (familles clients), GCPREGM (modes de règlement), GCPREFUS (motifs de refus),
        pièces de vente : GCPEDEV devis, GCPECOM commandes, GCPEBL bons de livraison, GCPEFAC factures
        (entêtes ; lignes : GCPLDEV, GCPLCOM, GCPLBL, GCPLFAC). Attention : une table inconnue renvoie 0 ligne.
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
            preview = build_preview(
                title=title,
                customer=customer,
                lines=make_drafts(lines),
                folder_parameters=folder,
                fallback_validity_days=config.quote_validity_days,
                default_depot_ident=config.default_depot_ident,
            )
            return store_preview(StoredPreview(0, preview, build_quote_xml(preview)))
        return run(action)

    def make_drafts(lines: list[QuoteLineInput]) -> list[DraftLine]:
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
                    chapter=line.chapter,
                ))
            return drafts

    def store_preview(stored: StoredPreview) -> dict:
        now = time.time()
        for key in [k for k, v in previews.items() if v.expires_at < now]:
            previews.pop(key, None)
        preview_id = secrets.token_hex(6)
        stored.expires_at = now + PREVIEW_TTL_SECONDS
        previews[preview_id] = stored
        result = stored.preview.summary()
        result["preview_id"] = preview_id
        result["creation_autorisee"] = config.write_enabled
        result["a_faire"] = (
            "Montrer cet aperçu à l'utilisateur et attendre sa validation explicite avant "
            + ("apply_quote_update." if stored.update_of else "create_quote.")
        )
        return result

    @mcp.tool()
    def create_quote(preview_id: str, confirm: bool = False) -> Any:
        """Crée réellement dans Oxygène le devis d'un aperçu (preview_quote) validé par l'utilisateur.

        confirm doit valoir True, et seulement après accord explicite de l'utilisateur sur l'aperçu.
        """
        stored = previews.get(preview_id)
        if not stored or stored.expires_at < time.time():
            return {"erreur": "Aperçu introuvable ou expiré : relance preview_quote."}
        if stored.update_of:
            return {"erreur": "Cet aperçu modifie un devis existant : utilise apply_quote_update."}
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

    # ------------------------------------------------------------------ écritures avec confirmation

    def backup(kind: str, ident: str, content: str) -> str:
        folder = config.backup_directory
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{datetime.now():%Y%m%d-%H%M%S}_{kind}_{re.sub(r'[^\w-]+', '_', ident)}.xml"
        path.write_text(content, encoding="utf-8")
        return str(path)

    def find_quote(numero: str) -> Row:
        """Entête du devis lue en direct (GetPieceInfos). Constaté : GetTable peut renvoyer un état périmé
        pendant plusieurs minutes après une écriture, GetPieceInfos / GetClient non."""
        row = client.find_one("GCPEDEV", "NUMERO_DOC", numero)
        if not row:
            raise ValueError(f"Aucun devis Oxygène avec le numéro {numero}.")
        try:
            header, _ = parse_piece(client.get_piece(row["IDENT"]))
            return {**row, **header}
        except Exception:
            return row

    def live_client(ident: str) -> Row:
        try:
            data = client.read_operation("GetClient", {"IDENT": ident})
        except Exception:
            return {}
        rows = data.get("WEBS_CLI") if isinstance(data, dict) else None
        return rows[0] if rows and isinstance(rows[0], dict) else {}

    def created_client(code: str, response: str) -> Row | None:
        """Retrouve le client qui vient d'être créé, en laissant à Oxygène le temps de l'afficher."""
        for delay in (0, *READBACK_DELAYS_SECONDS):
            if delay:
                time.sleep(delay)
            for ident in find_values(xml_to_records(response), "IDENT"):
                row = live_client(ident)
                if (row.get("CODE") or "").strip().upper() == code:
                    return row
            row = client.find_one("GCPCLI", "CODE", code)
            if row:
                return {**row, **live_client(row["IDENT"])}
        return None

    def create_address(client_ident: str, record: dict[str, str]) -> str:
        """Crée une adresse du client et renvoie son IDENT, sans confondre avec une adresse déjà présente."""
        def idents() -> list[str]:
            # Attention : d'autres adresses (banque GCPBANQ…) peuvent avoir le même COMPOSANT_IDENT.
            return [a["IDENT"] for a in client.get_table("GCPADR", f"COMPOSANT_IDENT={filter_literal(client_ident)}")
                    if (a.get("COMPOSANT") or "").strip() == "GCPCLI" and a.get("IDENT")]

        before = set(idents())
        response = client.write("SetAdresse", {"value": record_xml("GCPADR", {**record, "COMPOSANT_IDENT": client_ident})})
        ident = next(iter(find_values(xml_to_records(response), "IDENT")), None)
        for delay in (0, *READBACK_DELAYS_SECONDS):
            if ident:
                return ident
            if delay:
                time.sleep(delay)
            ident = next((i for i in idents() if i not in before), None)
        if not ident:
            raise ValueError("adresse envoyée mais pas encore visible : attendre avant de la recréer")
        return ident

    def live_address(ident: str) -> Row:
        try:
            data = client.read_operation("GetAdresse", {"IDENT": ident})
        except Exception:
            return {}
        rows = data.get("WEBS_ADR") if isinstance(data, dict) else None
        return rows[0] if rows and isinstance(rows[0], dict) else {}

    def quote_state(row: Row) -> str:
        # Constaté dans Oxygène : VALIDEE 0 = en cours, 1 = validé (accepté), 2 = refusé (avec GCPREFUS_IDENT).
        validee = (row.get("VALIDEE") or "0").strip()
        if (row.get("GCPREFUS_IDENT") or "").strip() or validee == "2":
            return "refusé"
        if validee not in {"", "0"}:
            return "validé"
        return "en cours"

    def store_action(summary: dict, execute: Callable[[], dict]) -> dict:
        now = time.time()
        for key in [k for k, v in actions.items() if v.expires_at < now]:
            actions.pop(key, None)
        action_id = secrets.token_hex(6)
        actions[action_id] = StoredAction(now + PREVIEW_TTL_SECONDS, summary, execute)
        return {
            **summary,
            "action_id": action_id,
            "ecriture_autorisee": config.write_enabled,
            "a_faire": "Montrer ce résumé à l'utilisateur et attendre son accord explicite avant confirm_oxygen_action.",
        }

    @mcp.tool()
    def preview_quote_update(numero: str, lines: list[QuoteLineInput], title: str | None = None) -> Any:
        """Prépare la MODIFICATION d'un devis existant (même numéro) sans rien écrire.

        lines : la liste COMPLÈTE des lignes du devis après modification (partir de quote_as_template).
        title : nouvel objet (vide = objet actuel). Renvoie l'aperçu, l'avant / après et un preview_id pour
        apply_quote_update. Impossible sur un devis validé ou refusé.
        """
        def action():
            row = find_quote(numero)
            state = quote_state(row)
            if state != "en cours":
                return {"erreur": f"Le devis {numero} est {state} : il ne peut plus être modifié."}
            original = client.get_piece(row.get("IDENT", ""))
            header, old_lines = parse_piece(original)
            customer_row = client.find_one("GCPCLI", "CODE", header.get("GCPCLI_CODE", ""))
            if not customer_row:
                return {"erreur": f"Client {header.get('GCPCLI_CODE')} du devis introuvable dans Oxygène."}
            preview = build_preview(
                title=(title or "").strip() or header.get("DESIG", ""),
                customer=resolve_customer(customer_row),
                lines=make_drafts(lines),
                folder_parameters=client.get_folder_parameters(),
                fallback_validity_days=config.quote_validity_days,
                default_depot_ident=config.default_depot_ident,
            )
            preview.quote_date = _day(header.get("DATE_CREATION")) or preview.quote_date
            preview.valid_until = _day(header.get("DATE_FIN_VALIDITE")) or preview.valid_until
            # full_lines : en mise à jour, Oxygène ignore les lignes articles sans IDENT / NUMERO vides ni QTE_TRF
            # (constaté sur le devis de test 26000455 le 11/12/2026).
            stored = StoredPreview(0, preview, build_quote_xml(preview, header, full_lines=True),
                                   update_of=header, original_xml=original)
            result = store_preview(stored)
            result["modification_du_devis"] = numero
            result["avant"] = {
                "objet": header.get("DESIG"),
                "total_ht": _num(header.get("HT")),
                "total_ttc": _num(header.get("TTC")),
                "lignes_articles": sum(1 for l in old_lines if (l.get("GCPARTIC_CODE") or "").strip()),
            }
            return result
        return run(action)

    @mcp.tool()
    def apply_quote_update(preview_id: str, confirm: bool = False) -> Any:
        """Applique dans Oxygène la modification préparée par preview_quote_update (même numéro de devis).

        confirm doit valoir True, et seulement après accord explicite de l'utilisateur sur l'avant / après.
        Une sauvegarde du devis d'origine est enregistrée sur le poste avant l'écriture.
        """
        stored = previews.get(preview_id)
        if not stored or stored.expires_at < time.time() or not stored.update_of:
            return {"erreur": "Aperçu de modification introuvable ou expiré : relance preview_quote_update."}
        if not confirm:
            return {"erreur": "Modification non confirmée. Passe confirm=True après accord de l'utilisateur."}

        def action():
            header = stored.update_of
            ident = header.get("IDENT", "")
            # Le devis a-t-il changé depuis l'aperçu (modifié dans Oxygène entre-temps) ?
            current, _ = parse_piece(client.get_piece(ident))
            for key in ("DATE_MAJ", "HEURE_MAJ", "HT"):
                if (current.get(key) or "") != (header.get(key) or ""):
                    previews.pop(preview_id, None)
                    return {"erreur": "Le devis a été modifié dans Oxygène depuis l'aperçu : relance preview_quote_update."}
            saved = backup("devis", header.get("NUMERO_DOC", ident), stored.original_xml)
            previews.pop(preview_id, None)
            client.write("SetDevis", {"value": stored.xml, "ctrl": 0}, invalidate=("GCPEDEV",))
            result: dict[str, Any] = {"modifie": True, "numero": header.get("NUMERO_DOC"), "sauvegarde_avant": saved}
            try:
                after, lines = parse_piece(client.get_piece(ident))
                expected_lines = sum(1 for l in stored.preview.lines if l.kind == "ARTICLE")
                got_lines = sum(1 for l in lines if (l.get("GCPARTIC_CODE") or "").strip())
                control = {
                    "total_ht": _num(after.get("HT")), "total_ttc": _num(after.get("TTC")),
                    "lignes_articles": got_lines,
                }
                problems = []
                if got_lines != expected_lines:
                    problems.append(f"{got_lines} lignes articles dans Oxygène au lieu de {expected_lines}")
                if control["total_ht"] is not None and abs(control["total_ht"] - stored.preview.amount_excl_tax) > 0.01:
                    problems.append(f"total HT {control['total_ht']} au lieu de {stored.preview.amount_excl_tax}")
                if problems:
                    control["anomalies"] = problems
                    control["a_faire"] = (
                        "Prévenir l'utilisateur : le devis dans Oxygène ne correspond pas à l'aperçu. "
                        f"Le devis d'origine est sauvegardé dans {saved}. Ne pas relancer la modification."
                    )
                result["controle_oxygene"] = control
            except Exception as exc:
                result["controle_oxygene"] = f"Relecture impossible ({exc}). Vérifier le devis dans Oxygène."
            return result
        return run(action)

    @mcp.tool()
    def diagnose_quote_update(numero: str, lines: list[QuoteLineInput], variant: str, confirm: bool = False) -> Any:
        """DIAGNOSTIC : essaie une façon d'envoyer la modification d'un devis et renvoie la réponse brute d'Oxygène.

        Fonctionne UNIQUEMENT sur un devis dont l'objet contient « TEST CLAUDE ». confirm=True après accord.
        variant :
          base       même envoi que apply_quote_update (SetDevis, ctrl=0)
          ctrl1      SetDevis avec ctrl=1
          settest    SetDevisTest au lieu de SetDevis
          numeros    chaque ligne reçoit un NUMERO « IDENT_DEVIS|00001… »
          sans_depot lignes articles sans GCPDEPOT_IDENT
          idents     les lignes existantes gardent leur IDENT (par position et par type article / texte)
          champs_complets   lignes articles avec IDENT / NUMERO vides, QTE_TRF et PRIX (comme les lignes texte)
          settest_complets  même chose avec SetDevisTest (simulation, rien n'est écrit)
        """
        variants = {"base", "ctrl1", "settest", "numeros", "sans_depot", "idents", "champs_complets",
                    "settest_complets"}
        if variant not in variants:
            return {"erreur": f"variant doit être l'une de : {', '.join(sorted(variants))}."}
        if not confirm:
            return {"erreur": "Passe confirm=True après accord de l'utilisateur."}

        def action():
            row = find_quote(numero)
            if "TEST CLAUDE" not in (row.get("DESIG") or "").upper():
                return {"erreur": "Diagnostic réservé aux devis dont l'objet contient « TEST CLAUDE »."}
            original = client.get_piece(row["IDENT"])
            header, old_lines = parse_piece(original)
            preview = build_preview(
                title=header.get("DESIG", ""),
                customer=resolve_customer(client.find_one("GCPCLI", "CODE", header.get("GCPCLI_CODE", "")) or {}),
                lines=make_drafts(lines),
                folder_parameters=client.get_folder_parameters(),
                fallback_validity_days=config.quote_validity_days,
                default_depot_ident=config.default_depot_ident,
            )
            preview.quote_date = _day(header.get("DATE_CREATION")) or preview.quote_date
            preview.valid_until = _day(header.get("DATE_FIN_VALIDITE")) or preview.valid_until
            xml = build_quote_xml(preview, header, full_lines=variant in {"champs_complets", "settest_complets"})
            blocks = re.findall(r"<GCPLDEV>[\s\S]*?</GCPLDEV>", xml)
            if variant == "numeros":
                for i, block in enumerate(blocks, start=1):
                    xml = xml.replace(block, block.replace("<NUMERO></NUMERO>", "").replace(
                        "<GCPLDEV>", f"<GCPLDEV><NUMERO>{header['IDENT']}|{i:05d}</NUMERO>", 1), 1)
            elif variant == "sans_depot":
                xml = re.sub(r"<GCPDEPOT_IDENT>[^<]*</GCPDEPOT_IDENT>", "", xml)
            elif variant == "idents":
                old_articles = [l for l in old_lines if (l.get("GCPARTIC_CODE") or "").strip()]
                old_texts = [l for l in old_lines if not (l.get("GCPARTIC_CODE") or "").strip()]
                for block in blocks:
                    pool = old_articles if "<GCPARTIC_CODE>" in block else old_texts
                    if not pool:
                        continue
                    old = pool.pop(0)
                    new_block = re.sub(r"<IDENT></IDENT>", "", block)
                    new_block = new_block.replace("<GCPLDEV>", f"<GCPLDEV><IDENT>{old['IDENT']}</IDENT>", 1)
                    xml = xml.replace(block, new_block, 1)
            saved = backup("devis-diagnostic", f"{numero}-{variant}", original)
            operation = "SetDevisTest" if variant in {"settest", "settest_complets"} else "SetDevis"
            response = client.write(operation, {"value": xml, "ctrl": 1 if variant == "ctrl1" else 0},
                                    invalidate=("GCPEDEV",), raise_on_refusal=False)
            after, new_lines = parse_piece(client.get_piece(row["IDENT"]))
            return {
                "variant": variant,
                "operation": operation,
                "sauvegarde_avant": saved,
                "reponse_oxygene": response[:1500],
                "lignes_dans_la_reponse": [
                    {"ident": m.group(1) or None, "code": m.group(2) or None}
                    for m in re.finditer(
                        r"<GCPLDEV>(?:(?!</GCPLDEV>)[\s\S])*?(?:<IDENT>([^<]*)</IDENT>)?(?:(?!</GCPLDEV>)[\s\S])*?"
                        r"(?:<GCPARTIC_CODE>([^<]*)</GCPARTIC_CODE>)?(?:(?!</GCPLDEV>)[\s\S])*?</GCPLDEV>", response)
                ],
                "apres": {
                    "total_ht": _num(after.get("HT")),
                    "lignes": [
                        {"ident": l.get("IDENT"), "style": l.get("STYLE"), "code": l.get("GCPARTIC_CODE") or None,
                         "texte": l.get("DESIG"), "qte": _num(l.get("QTE")), "ht": _num(l.get("HT"))}
                        for l in new_lines
                    ],
                },
                "attendu": {"total_ht": preview.amount_excl_tax,
                            "lignes_articles": sum(1 for l in preview.lines if l.kind == "ARTICLE")},
            }
        return run(action)

    @mcp.tool()
    def prepare_quote_refusal(numero: str, motif_code: str) -> Any:
        """Prépare le passage d'un devis en « refusé » avec un motif Oxygène (rien n'est écrit).

        motif_code : code du motif de refus (table GCPREFUS, ex. PRIX, SOLUTION, PLUSBESOIN, REPORT, AUTRE).
        """
        def action():
            row = find_quote(numero)
            state = quote_state(row)
            if state != "en cours":
                return {"erreur": f"Le devis {numero} est déjà {state}."}
            motifs = client.get_table("GCPREFUS")
            motif = next((m for m in motifs if (m.get("CODE") or "").strip().upper() == motif_code.strip().upper()), None)
            if not motif:
                return {"erreur": f"Motif {motif_code} inconnu.",
                        "motifs": [{"code": m.get("CODE"), "libelle": m.get("DESIG")} for m in motifs]}

            def execute():
                response = client.write("RefuseDevis", {"IDENT": row["IDENT"], "IDENT_REFUS": motif["IDENT"]},
                                        invalidate=("GCPEDEV",))
                after = find_quote(numero)
                result = {"refuse": quote_state(after) == "refusé", "numero": numero,
                          "etat_dans_oxygene": quote_state(after), "motif": motif.get("DESIG")}
                if not result["refuse"]:
                    result["reponse_oxygene"] = xml_to_records(response)
                    result["a_faire"] = (
                        "Oxygène a accepté la demande mais la relecture montre encore l'ancien état. Constaté le "
                        "11/12/2026 : le refus apparaissait quelques minutes plus tard. Dire à l'utilisateur de vérifier "
                        "dans Oxygène ; ne pas relancer (prepare_quote_refusal dira « déjà refusé » une fois visible)."
                    )
                return result

            return store_action({
                "action": "Refuser le devis",
                "devis": numero, "client": row.get("GCPCLI_DESIG"), "objet": row.get("DESIG"),
                "motif": f"{motif.get('CODE')} - {motif.get('DESIG')}",
            }, execute)
        return run(action)

    @mcp.tool()
    def prepare_quote_validation(numero: str) -> Any:
        """Prépare la validation DÉFINITIVE d'un devis dans Oxygène (devis accepté), sans rien écrire.

        Après validation, le devis ne peut plus être modifié.
        """
        def action():
            row = find_quote(numero)
            state = quote_state(row)
            if state != "en cours":
                return {"erreur": f"Le devis {numero} est déjà {state}."}

            def execute():
                response = client.write("ValideDocument", {"IDENT": row["IDENT"], "table": "GCPEDEV"},
                                        invalidate=("GCPEDEV",))
                after = find_quote(numero)
                result = {"valide": quote_state(after) == "validé", "numero": numero, "etat_dans_oxygene": quote_state(after)}
                if not result["valide"]:
                    result["reponse_oxygene"] = xml_to_records(response)
                    result["a_faire"] = (
                        "La relecture montre encore l'ancien état : dire à l'utilisateur de vérifier dans Oxygène "
                        "dans quelques minutes, sans relancer la validation."
                    )
                return result

            return store_action({
                "action": "Valider définitivement le devis (accepté)",
                "devis": numero, "client": row.get("GCPCLI_DESIG"), "objet": row.get("DESIG"),
                "total_ht": _num(row.get("HT")),
                "attention": "Action définitive : le devis ne pourra plus être modifié ensuite.",
            }, execute)
        return run(action)

    @mcp.tool()
    def prepare_quote_transformation(numero: str, target: str, date: str | None = None) -> Any:
        """Prépare la transformation d'un devis en commande, bon de livraison ou facture (rien n'est écrit).

        target : « commande », « bl » ou « facture ». date : date de la nouvelle pièce AAAA-MM-JJ (vide = aujourd'hui).
        """
        def action():
            key = (target or "").strip().lower()
            if key not in {"commande", "bl", "facture"}:
                return {"erreur": "target doit valoir « commande », « bl » ou « facture »."}
            row = find_quote(numero)
            if quote_state(row) == "refusé":
                return {"erreur": f"Le devis {numero} est refusé : il ne peut pas être transformé."}
            day = (date or "").strip() or today_paris()
            try:
                datetime.strptime(day, "%Y-%m-%d")
            except ValueError:
                return {"erreur": "date doit être au format AAAA-MM-JJ."}
            dest = PIECE_TABLES[key]

            def execute():
                before = {r.get("IDENT") for r in client.get_table(dest, f"GCPCLI_CODE={filter_literal(row.get('GCPCLI_CODE', ''))}")}
                response = client.write("TransformerDocument", {
                    "tablesrc": "GCPEDEV", "tabledest": dest, "IDENT": row["IDENT"],
                    "date": to_oxygen_datetime(day), "ctrlstock": 0,
                }, invalidate=("GCPEDEV",))
                # Oxygène renvoie <RESULTAT><LIB>OK</LIB><IDENT>…</IDENT> : on relit la pièce créée par cet IDENT.
                created = []
                for new_ident in find_values(xml_to_records(response), "IDENT"):
                    if new_ident != row["IDENT"]:
                        try:
                            piece = first_row(client._read("GetPieceInfos", {"table": dest, "IDENT": new_ident}), dest)
                        except Exception:
                            piece = None
                        created += [piece] if piece else client.get_table(dest, f"IDENT={filter_literal(new_ident)}")
                if not created:
                    created = [r for r in client.get_table(dest, f"GCPCLI_CODE={filter_literal(row.get('GCPCLI_CODE', ''))}")
                               if r.get("IDENT") not in before]
                result: dict[str, Any] = {"transforme": True, "devis": numero, "en": key}
                if created:
                    result["piece_creee"] = [{"numero": r.get("NUMERO_DOC"), "ident": r.get("IDENT"),
                                              "total_ht": _num(r.get("HT")), "total_ttc": _num(r.get("TTC"))} for r in created]
                else:
                    result["reponse_oxygene"] = xml_to_records(response)
                    result["a_faire"] = "Aucune nouvelle pièce retrouvée : vérifier dans Oxygène avant de relancer."
                return result

            summary = {
                "action": f"Transformer le devis en {key}",
                "devis": numero, "client": row.get("GCPCLI_DESIG"), "objet": row.get("DESIG"),
                "total_ht": _num(row.get("HT")), "total_ttc": _num(row.get("TTC")), "date_de_la_piece": day,
            }
            if key == "facture":
                summary["attention"] = ("Une facture a un numéro définitif et ne peut pas être supprimée : "
                                        "seul un avoir pourra l'annuler.")
            return store_action(summary, execute)
        return run(action)

    def checked_changes(changes: dict[str, str] | None, record: Row, what: str) -> dict[str, str]:
        result: dict[str, str] = {}
        for key, value in (changes or {}).items():
            name = key.strip().upper()
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,40}", name):
                raise ValueError(f"Champ {key!r} invalide.")
            if name in PROTECTED_FIELDS:
                raise ValueError(f"Le champ {name} de la {what} ne peut pas être modifié par le connecteur.")
            result[name] = "" if value is None else str(value).strip()
        return result

    @mcp.tool()
    def prepare_client_update(
        code: str,
        client_fields: dict[str, str] | None = None,
        address_fields: dict[str, str] | None = None,
    ) -> Any:
        """Prépare la modification d'une fiche client Oxygène (rien n'est écrit).

        client_fields : champs de la fiche (table GCPCLI), ex. {"DESIG": "…", "SIRET": "…", "GCPFCLT_IDENT": "2"}.
        address_fields : champs de l'adresse principale (table GCPADR), ex. {"ADRESSE": "…", "CP": "…", "VILLE": "…"}.
        Utiliser read_oxygen_table (GCPCLI / GCPADR) pour voir les noms de champs existants.
        """
        def action():
            row = client.find_one("GCPCLI", "CODE", code)
            if not row:
                return {"erreur": f"Aucun client Oxygène avec le code {code}."}
            # Base de l'écriture = état réel (GetClient) : GetTable peut être périmé et écraserait un
            # changement récent en renvoyant toute la fiche.
            row = {**row, **live_client(row["IDENT"])}
            cli_changes = checked_changes(client_fields, row, "fiche client")
            address = None
            adr_changes: dict[str, str] = {}
            if address_fields:
                address = client.find_one("GCPADR", "IDENT", row.get("GCPADRF_IDENT", ""))
                if address:
                    address = {**address, **live_address(address["IDENT"])}
                if not address:
                    return {"erreur": "Adresse principale du client introuvable : impossible de la modifier."}
                adr_changes = checked_changes(address_fields, address, "adresse")
            if not cli_changes and not adr_changes:
                return {"erreur": "Aucun changement demandé."}
            diff = {k: {"avant": row.get(k, ""), "apres": v} for k, v in cli_changes.items() if row.get(k, "") != v}
            diff_adr = {k: {"avant": (address or {}).get(k, ""), "apres": v}
                        for k, v in adr_changes.items() if (address or {}).get(k, "") != v}
            new_fields = [k for k in [*cli_changes] if k not in row] + [k for k in adr_changes if address and k not in address]

            def execute():
                saved = backup("client", code, json.dumps({"GCPCLI": row, "GCPADR": address}, ensure_ascii=False, indent=1))
                if cli_changes:
                    client.write("SetClient", {"value": record_xml("GCPCLI", {**row, **cli_changes})}, invalidate=("GCPCLI",))
                if adr_changes and address:
                    client.write("SetAdresse", {"value": record_xml("GCPADR", {**address, **adr_changes})})
                after = live_client(row["IDENT"]) or client.find_one("GCPCLI", "CODE", code) or {}
                after_adr = (live_address(row.get("GCPADRF_IDENT", ""))
                             or client.find_one("GCPADR", "IDENT", row.get("GCPADRF_IDENT", ""))) if adr_changes else None
                not_applied = [k for k, v in cli_changes.items() if after.get(k, "") != v]
                not_applied += [k for k, v in adr_changes.items() if after_adr is not None and after_adr.get(k, "") != v]
                result = {"modifie": True, "client": code, "sauvegarde_avant": saved}
                if not_applied:
                    result["champs_non_pris_en_compte"] = not_applied
                return result

            summary = {"action": "Modifier la fiche client", "client": f"{code} - {row.get('DESIG')}",
                       "fiche": diff, "adresse": diff_adr}
            if new_fields:
                summary["attention"] = f"Champs absents de la fiche actuelle (nom à vérifier) : {', '.join(new_fields)}"
            return store_action(summary, execute)
        return run(action)

    @mcp.tool()
    def prepare_client_creation(
        code: str,
        name: str,
        family_code: str,
        address: str,
        postal_code: str,
        city: str,
        country: str = "FRANCE",
        siret: str | None = None,
        payment_mode_ident: str | None = None,
        extra_address_fields: dict[str, str] | None = None,
        vat_number: str | None = None,
        delivery_address_fields: dict[str, str] | None = None,
        contact: dict[str, str] | None = None,
    ) -> Any:
        """Prépare la création d'une fiche client (prospect) dans Oxygène, sans rien écrire.

        Si le client existe déjà avec le même SIRET mais sans adresse (création interrompue), prépare
        seulement l'ajout de l'adresse. vat_number : numéro de TVA intracommunautaire (champ CEE).
        extra_address_fields connus : NOM, ADRESSE2, REGION, TEL, MOBILE, FAX, EMAIL, SITEWEB.
        delivery_address_fields : adresse de livraison si elle est différente (NOM, ADRESSE, ADRESSE2, CP, VILLE,
        REGION, TEL, EMAIL...). contact : interlocuteur (NOM obligatoire, PRENOM, FONCTION).

        family_code : famille client (table GCPFCLT : ADM, SOCIETE, PART, ECOLE, ASSO, PARTENAI, SANTE…).
        payment_mode_ident : régime fiscal / TVA (table GCPREGM : 1 ASSUJ assujetti, 2 UE, 3 HORS_UE, 4 EXO) ;
        vide = le plus utilisé par les clients existants. (Nom historique du paramètre : ce n'est pas le mode de règlement.)
        extra_address_fields : autres champs de l'adresse (table GCPADR), ex. téléphone ou e-mail.
        """
        def action():
            code_clean = code.strip().upper()
            if not re.fullmatch(r"[A-Z0-9_.-]{2,20}", code_clean):
                return {"erreur": "Code client invalide : 2 à 20 caractères, lettres, chiffres, _ . -"}
            siret_clean = re.sub(r"\s", "", siret or "")
            vat_clean = re.sub(r"\s", "", vat_number or "").upper()
            existing = client.find_one("GCPCLI", "CODE", code_clean)
            if existing:
                existing = {**existing, **live_client(existing["IDENT"])}
                same = siret_clean and siret_clean == (existing.get("SIRET") or "").strip()
                if not same or (existing.get("GCPADRF_IDENT") or "").strip():
                    return {"erreur": f"Le code client {code_clean} existe déjà dans Oxygène."}
            families = client.get_table("GCPFCLT")
            family = next((f for f in families if (f.get("CODE") or "").strip().upper() == family_code.strip().upper()), None)
            if not family:
                return {"erreur": f"Famille {family_code} inconnue.",
                        "familles": [{"code": f.get("CODE"), "libelle": f.get("DESIG")} for f in families]}
            modes = client.get_table("GCPREGM")
            if payment_mode_ident:
                mode = next((m for m in modes if m.get("IDENT") == payment_mode_ident.strip()), None)
            else:
                counts: dict[str, int] = {}
                for c in client._cached_table("GCPCLI"):
                    ident = (c.get("GCPREGM_IDENT") or "").strip()
                    if ident:
                        counts[ident] = counts.get(ident, 0) + 1
                best = max(counts, key=counts.get) if counts else None
                mode = next((m for m in modes if m.get("IDENT") == best), None)
            if not mode:
                return {"erreur": "Régime fiscal introuvable.",
                        "regimes": [{"ident": m.get("IDENT"), "libelle": m.get("DESIG")} for m in modes]}
            extra = checked_changes(extra_address_fields, {}, "adresse")
            cli_record = {
                "IDENT": "", "CODE": code_clean, "DESIG": name.strip(), "SIRET": siret_clean,
                "GCPFCLT_IDENT": family["IDENT"], "GCPREGM_IDENT": mode["IDENT"], "MONNAIE_CAPITAL_IDENT": "EUR",
            }
            if vat_clean:
                cli_record["CEE"] = vat_clean
            adr_record = {
                "IDENT": "", "COMPOSANT": "GCPCLI", "COMPOSANT_IDENT": "", "TYPE": "0",
                "ADRESSE": address.strip(), "CP": postal_code.strip(), "VILLE": city.strip().upper(),
                "PAYS": country.strip().upper(), "TEMOIN": "1", "SIRET": siret_clean, **extra,
            }

            delivery_record: dict[str, str] | None = None
            if delivery_address_fields:
                delivery = checked_changes(delivery_address_fields, {}, "adresse de livraison")
                if not delivery.get("ADRESSE") or not delivery.get("CP") or not delivery.get("VILLE"):
                    return {"erreur": "Adresse de livraison incomplète : ADRESSE, CP et VILLE sont obligatoires."}
                delivery_record = {"IDENT": "", "COMPOSANT": "GCPCLI", "COMPOSANT_IDENT": "", "TYPE": "0",
                                   "PAYS": country.strip().upper(), "TEMOIN": "0", **delivery}
            contact_record: dict[str, str] | None = None
            if contact:
                person = checked_changes(contact, {}, "fiche contact")
                if not person.get("NOM"):
                    return {"erreur": "Contact incomplet : NOM est obligatoire."}
                contact_record = {"IDENT": "", "TIERS_IDENT": "", **person}

            def execute():
                steps: list[str] = []
                current = client.find_one("GCPCLI", "CODE", code_clean)
                if existing:
                    created = {**existing, **live_client(existing["IDENT"])}
                    if (created.get("GCPADRF_IDENT") or "").strip():
                        return {"erreur": f"Le client {code_clean} a déjà une adresse : rien n'a été modifié."}
                    steps.append(f"fiche client déjà présente (IDENT {created['IDENT']})")
                elif current:
                    return {"erreur": f"Le code client {code_clean} existe déjà dans Oxygène : rien n'a été créé."}
                else:
                    response = client.write("SetClient", {"value": record_xml("GCPCLI", cli_record)}, invalidate=("GCPCLI",))
                    created = created_client(code_clean, response)
                    if not created:
                        return {"erreur": "Fiche envoyée, mais Oxygène ne l'affiche pas encore. Ne pas la recréer : attendre "
                                          "une minute, puis relancer prepare_client_creation avec les mêmes informations "
                                          "(le connecteur ajoutera seulement l'adresse manquante)."}
                    steps.append(f"fiche client créée (IDENT {created['IDENT']})")
                result: dict[str, Any] = {"cree": not existing, "client": code_clean, "ident": created["IDENT"], "etapes": steps}
                try:
                    addr_ident = create_address(created["IDENT"], adr_record)
                    steps.append(f"adresse créée (IDENT {addr_ident})")
                    delivery_ident = addr_ident
                    if delivery_record:
                        delivery_ident = create_address(created["IDENT"], delivery_record)
                        steps.append(f"adresse de livraison créée (IDENT {delivery_ident})")
                    linked_fields = {"GCPADRF_IDENT": addr_ident, "GCPADRL_IDENT": delivery_ident}
                    if vat_clean:
                        linked_fields["CEE"] = vat_clean
                    client.write("SetClient", {"value": record_xml("GCPCLI", {**created, **linked_fields})},
                                 invalidate=("GCPCLI",))
                    linked = live_client(created["IDENT"])
                    if linked.get("GCPADRF_IDENT") == addr_ident:
                        steps.append("adresse rattachée à la fiche (facturation et livraison), vérifié")
                    else:
                        result["attention"] = "Adresse envoyée mais pas encore visible sur la fiche : vérifier dans Oxygène."
                except Exception as exc:
                    result["attention"] = (f"Fiche créée, mais l'adresse n'a pas pu être enregistrée ou rattachée ({exc}). "
                                           "La compléter dans Oxygène avant de faire un devis pour ce client.")
                    return result
                if contact_record:
                    try:
                        client.write("SetContactClient", {"value": record_xml(
                            "GCPCONTA", {**contact_record, "TIERS_IDENT": created["IDENT"]})})
                        steps.append("contact envoyé")
                    except Exception as exc:
                        result["attention_contact"] = f"Fiche complète, mais contact non enregistré ({exc}) : l'ajouter dans Oxygène."
                return result

            return store_action({
                "action": "Ajouter l'adresse d'un client déjà créé" if existing else "Créer une fiche client",
                "client": {"code": code_clean, "nom": (existing or {}).get("DESIG") or name.strip(), "siret": siret_clean or None,
                           "tva_intracom": vat_clean or None,
                           "famille": f"{family.get('CODE')} - {family.get('DESIG')}",
                           "regime_fiscal": mode.get("DESIG") or mode.get("IDENT")},
                "adresse": {k: v for k, v in adr_record.items() if k in {"ADRESSE", "CP", "VILLE", "PAYS", *extra}},
                "adresse_livraison": ({k: v for k, v in delivery_record.items() if k not in {"IDENT", "COMPOSANT", "COMPOSANT_IDENT", "TYPE", "TEMOIN"}}
                                      if delivery_record else "identique à la facturation"),
                "contact": {k: v for k, v in contact_record.items() if k not in {"IDENT", "TIERS_IDENT"}} if contact_record else None,
            }, execute)
        return run(action)

    @mcp.tool()
    def confirm_oxygen_action(action_id: str, confirm: bool = False) -> Any:
        """Exécute dans Oxygène une action préparée par un outil prepare_… (fiche client, refus, validation,
        transformation). confirm doit valoir True, et seulement après accord explicite de l'utilisateur."""
        stored = actions.get(action_id)
        if not stored or stored.expires_at < time.time():
            return {"erreur": "Action introuvable ou expirée : relance l'outil prepare_… correspondant."}
        if not confirm:
            return {"erreur": "Action non confirmée. Passe confirm=True après accord de l'utilisateur."}
        if not config.write_enabled:
            return {"erreur": "Les écritures dans Oxygène sont désactivées (OXYGEN_MCP_WRITE_ENABLED=true dans le .env)."}
        actions.pop(action_id, None)  # une action ne s'exécute qu'une fois
        return run(stored.execute)

    return mcp


def main() -> None:
    server = create_server()
    server.run()


if __name__ == "__main__":
    main()
