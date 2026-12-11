"""Construction d'un devis Oxygène (aperçu + XML SetDevis).

Structure XML GCPEDEV (entête) / GCPLDEV (lignes) attendue par l'opération SetDevis d'Oxygène,
champs obligatoires et calculs des montants HT / TVA / TTC.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from oxygen_mcp.soap import Row, escape_xml, first_row, dataset_rows, parse_number, result_code
from oxygen_mcp.text import split_description


def round_money(value: float) -> float:
    return round(value + 1e-9, 2)


def fmt(value: float, decimals: int = 2) -> str:
    return f"{value:.{decimals}f}"


@dataclass
class Customer:
    ident: str
    code: str
    designation: str
    billing_address_ident: str
    delivery_address_ident: str
    payment_mode_ident: str
    currency: str = "EUR"


def resolve_customer(row: Row) -> Customer:
    ident = (row.get("IDENT") or "").strip()
    code = (row.get("CODE") or "").strip()
    designation = (row.get("DESIG") or "").strip()
    billing = (row.get("GCPADRF_IDENT") or "").strip()
    delivery = (row.get("GCPADRL_IDENT") or "").strip() or billing
    payment = (row.get("GCPREGM_IDENT") or "").strip()
    missing = [
        name for name, value in (
            ("IDENT", ident), ("CODE", code), ("DESIG", designation),
            ("GCPADRF_IDENT (adresse de facturation)", billing),
            ("GCPREGM_IDENT (mode de règlement)", payment),
        ) if not value
    ]
    if missing:
        raise ValueError(f"Fiche client Oxygène incomplète pour créer un devis : {', '.join(missing)}.")
    return Customer(ident, code, designation, billing, delivery, payment, (row.get("MONNAIE_IDENT") or "").strip() or "EUR")


@dataclass
class QuoteLine:
    kind: str  # "ARTICLE" ou "TEXT"
    description: str
    article_ident: str | None = None
    article_code: str | None = None
    quantity: float = 0.0
    unit_price: float = 0.0
    amount_excl_tax: float = 0.0
    vat_ident: str | None = None
    vat_rate: float = 0.0
    tax_amount: float = 0.0
    supplier_reference: str | None = None
    discount_pct: float = 0.0


@dataclass
class QuotePreview:
    title: str
    quote_date: str
    valid_until: str
    validity_days: int
    customer: Customer
    lines: list[QuoteLine]
    folder_parameters: Row
    default_depot_ident: str
    warnings: list[str] = field(default_factory=list)

    @property
    def article_lines(self) -> list[QuoteLine]:
        return [line for line in self.lines if line.kind == "ARTICLE"]

    @property
    def amount_excl_tax(self) -> float:
        return round_money(sum(line.amount_excl_tax for line in self.article_lines))

    @property
    def tax_amount(self) -> float:
        return round_money(sum(line.tax_amount for line in self.article_lines))

    @property
    def amount_incl_tax(self) -> float:
        return round_money(self.amount_excl_tax + self.tax_amount)

    @property
    def total_quantity(self) -> float:
        return sum(line.quantity for line in self.article_lines)

    def summary(self) -> dict:
        return {
            "titre": self.title,
            "client": {"code": self.customer.code, "nom": self.customer.designation, "ident": self.customer.ident},
            "date": self.quote_date,
            "valable_jusqu_au": self.valid_until,
            "lignes": [
                {
                    "type": "article",
                    "code_article": line.article_code,
                    "texte": line.description,
                    "quantite": line.quantity,
                    "prix_unitaire_ht": line.unit_price,
                    "total_ht": line.amount_excl_tax,
                    "tva_pct": line.vat_rate,
                    **({"remise_pct": line.discount_pct} if line.discount_pct else {}),
                }
                if line.kind == "ARTICLE"
                else {"type": "commentaire", "texte": line.description}
                for line in self.lines
            ],
            "total_ht": self.amount_excl_tax,
            "total_tva": self.tax_amount,
            "total_ttc": self.amount_incl_tax,
            "devise": self.customer.currency,
            "avertissements": self.warnings,
        }


def today_paris(now: datetime | None = None) -> str:
    current = now.astimezone(ZoneInfo("Europe/Paris")) if now else datetime.now(ZoneInfo("Europe/Paris"))
    return current.date().isoformat()


def add_days(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def to_oxygen_datetime(day: str) -> str:
    return f"{day}T00:00:00-00:00"


@dataclass
class DraftLine:
    article: Row
    quantity: float
    vat_rate: float
    unit_price: float | None = None
    description: str | None = None  # texte détaillé (sans la désignation article)
    comments_after: list[str] = field(default_factory=list)
    supplier_reference: str | None = None
    designation: str | None = None  # remplace la désignation catalogue (articles génériques)
    comments_before: list[str] = field(default_factory=list)  # titres de section, etc.
    discount_pct: float = 0.0  # remise en % sur la ligne


def _add_comments(preview: "QuotePreview", comments: list[str]) -> None:
    for comment in comments:
        if not comment or not comment.strip():
            continue
        first, rest = split_description(comment)
        for chunk in [first, *rest]:
            preview.lines.append(QuoteLine(kind="TEXT", description=chunk))


def build_preview(
    *,
    title: str,
    customer: Customer,
    lines: list[DraftLine],
    folder_parameters: Row,
    fallback_validity_days: int,
    default_depot_ident: str,
    now: datetime | None = None,
) -> QuotePreview:
    title = (title or "").strip()
    if not title:
        raise ValueError("Le devis doit avoir un titre (objet).")
    if not lines:
        raise ValueError("Le devis doit contenir au moins une ligne article.")

    validity_from_folder = parse_number(folder_parameters.get("DEVIS_VALIDITE"))
    validity_days = max(0, int(validity_from_folder if validity_from_folder is not None else fallback_validity_days))
    quote_date = today_paris(now)
    preview = QuotePreview(
        title=title,
        quote_date=quote_date,
        valid_until=add_days(quote_date, validity_days),
        validity_days=validity_days,
        customer=customer,
        lines=[],
        folder_parameters=folder_parameters,
        default_depot_ident=default_depot_ident,
    )

    for draft in lines:
        article = draft.article
        ident = (article.get("IDENT") or "").strip()
        code = (article.get("CODE") or "").strip()
        designation = (draft.designation or "").strip() or (article.get("DESIG") or "").strip()
        vat_ident = (article.get("GCPTVA_IDENT") or "").strip()
        unit_price = draft.unit_price if draft.unit_price is not None else parse_number(article.get("PUHT"))

        missing = [
            name for name, ok in (
                ("IDENT", ident), ("CODE", code), ("DESIG", designation),
                ("GCPTVA_IDENT", vat_ident), ("PUHT (prix)", unit_price is not None),
            ) if not ok
        ]
        if missing:
            raise ValueError(f"Article Oxygène {code or 'inconnu'} incomplet : {', '.join(missing)}.")
        if draft.quantity <= 0:
            raise ValueError(f"Quantité invalide pour l'article {code}.")
        discount = float(draft.discount_pct or 0)
        if not 0 <= discount < 100:
            raise ValueError(f"Remise invalide pour l'article {code} : {discount} % (entre 0 et 99,99).")

        # Désignation article + texte détaillé, sans répéter la désignation.
        detail_lines = [
            line.strip() for line in (draft.description or "").replace("\r\n", "\n").split("\n") if line.strip()
        ]
        while detail_lines and detail_lines[0].lower() == designation.lower():
            detail_lines.pop(0)
        raw = designation + ("\n" + "\n".join(detail_lines) if detail_lines else "")
        primary, overflow = split_description(raw)
        if overflow:
            preview.warnings.append(
                f"Texte de l'article {code} trop long pour une ligne Oxygène (2 x 48 caractères) : "
                f"le surplus est mis en {len(overflow)} ligne(s) commentaire sous l'article."
            )

        _add_comments(preview, draft.comments_before)
        amount = round_money(draft.quantity * unit_price * (1 - discount / 100))
        tax = round_money(amount * draft.vat_rate / 100)
        preview.lines.append(QuoteLine(
            kind="ARTICLE",
            description=primary,
            article_ident=ident,
            article_code=code,
            quantity=draft.quantity,
            unit_price=round_money(unit_price),
            amount_excl_tax=amount,
            vat_ident=vat_ident,
            vat_rate=draft.vat_rate,
            tax_amount=tax,
            supplier_reference=(draft.supplier_reference or None),
            discount_pct=discount,
        ))
        for comment in overflow:
            preview.lines.append(QuoteLine(kind="TEXT", description=comment))
        _add_comments(preview, draft.comments_after)

    return preview


def _el(name: str, value: object) -> str:
    if value is None or str(value) == "":
        return ""
    return f"<{name}>{escape_xml(str(value))}</{name}>"


def build_quote_xml(preview: QuotePreview) -> str:
    quote_date = to_oxygen_datetime(preview.quote_date)
    valid_until = to_oxygen_datetime(preview.valid_until)
    article_lines = preview.article_lines
    first_vat = article_lines[0].vat_ident if article_lines else ""
    params = preview.folder_parameters
    port_vat = (params.get("PORT_TVA_IDENT") or "").strip() or first_vat
    frais_vat = (params.get("FRAIS_TVA_IDENT") or "").strip()

    parts: list[str] = []
    for line in preview.lines:
        if line.kind == "TEXT":
            parts.append("".join([
                "<GCPLDEV>", "<IDENT></IDENT>", "<NUMERO></NUMERO>",
                _el("DESIG", line.description), _el("DATE_CREATION", quote_date),
                _el("QTE", "0.00"), _el("PUHT", "0.00"), _el("HT", "0.00"), _el("TAUX_REMISE", "0.00"),
                _el("QTT", "0.00"), _el("STYLE", "0"), _el("DETAIL", "0"), _el("QTE_SOLDEE", "0.00"),
                _el("COUTDEEE", "0.00"), _el("PUHTDEEE", "0.00"), _el("HTDEEE", "0.00"),
                _el("MT", "0.00"), _el("QTE_TRF", "0.00"), "</GCPLDEV>",
            ]))
            continue
        items = [
            "<GCPLDEV>",
            _el("GCPARTIC_IDENT", line.article_ident), _el("GCPARTIC_CODE", line.article_code),
            _el("DESIG", line.description), _el("DATE_CREATION", quote_date),
            _el("QTE", fmt(line.quantity)), _el("PUHT", fmt(line.unit_price)), _el("HT", fmt(line.amount_excl_tax)),
            _el("TAUX_REMISE", fmt(line.discount_pct)), _el("GCPTVA_IDENT", line.vat_ident),
            _el("GCPDEPOT_IDENT", preview.default_depot_ident),
            _el("QTT", "0.00"), _el("STYLE", "0"), _el("DETAIL", "0"), _el("QTE_SOLDEE", "0.00"),
            _el("COUTDEEE", "0.00"), _el("PUHTDEEE", fmt(line.unit_price)), _el("HTDEEE", fmt(line.amount_excl_tax)),
            # MT est indispensable : sans lui la TVA/TTC d'entête peut être recalculée à zéro.
            _el("MT", fmt(line.amount_excl_tax)),
        ]
        if line.supplier_reference:
            items.append(_el("INFO1", line.supplier_reference))
        items.append("</GCPLDEV>")
        parts.append("".join(items))

    ht, tva, ttc, qty = preview.amount_excl_tax, preview.tax_amount, preview.amount_incl_tax, preview.total_quantity
    c = preview.customer
    return "".join([
        '<?xml version="1.0" encoding="utf-8"?>',
        "<DataSet><NewDataSet><GCPEDEV>",
        # Champs techniques présents mais vides : Oxygène attribue IDENT et NUMERO_DOC.
        "<IDENT></IDENT>", "<NUMERO_DOC></NUMERO_DOC>",
        _el("DESIG", preview.title), "<ORIGINE></ORIGINE>", _el("DATE_CREATION", quote_date),
        "<DATE_LIVRAISON></DATE_LIVRAISON>", _el("VALIDEE", "0"),
        _el("GCPCLI_IDENT", c.ident), _el("GCPCLI_CODE", c.code), _el("GCPCLI_DESIG", c.designation),
        _el("GCPADRF_IDENT", c.billing_address_ident), _el("GCPADRL_IDENT", c.delivery_address_ident),
        "<GCPCONTA_IDENT></GCPCONTA_IDENT>", _el("GCPREGM_IDENT", c.payment_mode_ident),
        "<GCPEXP_IDENT></GCPEXP_IDENT>", "<GCPTRA_IDENT></GCPTRA_IDENT>", "<GCPREPR_IDENT></GCPREPR_IDENT>",
        "<GCPAPPOR_IDENT></GCPAPPOR_IDENT>", "<GCPREG_IDENT></GCPREG_IDENT>", "<GCPSOUCH_IDENT></GCPSOUCH_IDENT>",
        _el("BRUT", fmt(ht)), _el("HT", fmt(ht)), _el("TVA", fmt(tva)), _el("TPF", "0.00"), _el("TTC", fmt(ttc)),
        _el("TAUX_REMISE", "0.00"), _el("REMISE", "0.00"), _el("TAUX_ESCOMPTE", "0.00"), _el("ESCOMPTE", "0.00"),
        _el("PORT_HT", "0.00"), _el("PORT_TVA_IDENT", port_vat), _el("PORT_TVA", "0.00"), _el("PORT_TTC", "0.00"),
        _el("FRAIS_HT", "0.00"), _el("FRAIS_TVA_IDENT", frais_vat), _el("FRAIS_TVA", "0.00"), _el("FRAIS_TTC", "0.00"),
        _el("ACOMPTE", "0.00"), _el("NET_A_PAYER", fmt(ttc)), _el("QTNT", fmt(qty)), _el("QTT", fmt(qty)),
        _el("NBRE_JOURS", "0"), _el("ARRETE", "N"), _el("MONNAIE_IDENT", c.currency),
        _el("DATE_FIN_VALIDITE", valid_until), _el("MTNT_HT", fmt(ht)), _el("MTNT_TTC", fmt(ttc)),
        _el("PAIEANTICIPE", params.get("PAIEANTICIPE")), _el("PENRETARD", params.get("PENRETARD")),
        _el("RESPROPRIETE", params.get("RESPROPRIETE")), _el("HTDEEE", fmt(ht)),
        _el("MODE_CALCUL", "HT"), _el("AC_TRF", "0.00"),
        "".join(parts),
        "</GCPEDEV></NewDataSet></DataSet>",
    ])


@dataclass
class CreatedQuote:
    ident: str
    number: str


def parse_set_devis_response(xml: str) -> CreatedQuote:
    header = first_row(xml, "GCPEDEV")
    ident = (header or {}).get("IDENT", "").strip()
    number = (header or {}).get("NUMERO_DOC", "").strip()
    if not ident or not number:
        import re
        if re.search(r"<(?:\w+:)?Result\b", xml, re.I):
            raise ValueError(f"SetDevis Oxygène a retourné : {result_code(xml) or 'réponse vide'}. Aucun devis créé confirmé.")
        raise ValueError(f"Réponse SetDevis inattendue : {xml[:500]}")
    return CreatedQuote(ident=ident, number=number)


def parse_piece(xml: str) -> tuple[Row, list[Row]]:
    header = first_row(xml, "GCPEDEV")
    if not header:
        raise ValueError("La relecture Oxygène ne contient aucune entête de devis (GCPEDEV).")
    return header, dataset_rows(xml, "GCPLDEV")


def _line_order(row: Row, position: int) -> tuple[float, int]:
    number = parse_number(row.get("NUMERO"))
    return (number if number is not None else float(position), position)


def quote_to_template(header: Row, lines: list[Row]) -> dict:
    """Transforme un devis Oxygène existant en lignes réutilisables telles quelles par preview_quote.

    Les lignes commentaire placées avant un article deviennent ses comments_before, celles placées après
    (y compris la suite d'un texte trop long) ses comments_after. Prix, remises et textes sont repris à l'identique.
    """
    ordered = [row for _, row in sorted(((_line_order(r, i), r) for i, r in enumerate(lines)), key=lambda x: x[0])]
    template_lines: list[dict] = []
    pending: list[str] = []
    warnings: list[str] = []
    for row in ordered:
        code = (row.get("GCPARTIC_CODE") or "").strip()
        text = (row.get("DESIG") or "").replace("\r\n", "\n").strip()
        if not code:
            if text:
                (template_lines[-1]["comments_after"] if template_lines and not pending else pending).append(text)
            continue
        parts = [p.strip() for p in text.split("\n") if p.strip()]
        quantity = parse_number(row.get("QTE")) or 0.0
        if quantity <= 0:
            warnings.append(f"L'article {code} a une quantité de {quantity} dans le devis d'origine : à corriger avant l'aperçu.")
        line = {
            "article_code": code,
            "quantity": quantity,
            "unit_price_ht": parse_number(row.get("PUHT")),
            "discount_pct": parse_number(row.get("TAUX_REMISE")) or 0.0,
            "designation": parts[0] if parts else None,
            "description": "\n".join(parts[1:]) or None,
            "comments_before": pending,
            "comments_after": [],
        }
        if (row.get("INFO1") or "").strip():
            line["supplier_reference"] = row["INFO1"].strip()
        template_lines.append(line)
        pending = []
    if pending:
        if template_lines:
            template_lines[-1]["comments_after"].extend(pending)
        else:
            warnings.append("Le devis d'origine ne contient aucune ligne article : rien à reprendre.")
    return {
        "devis_origine": (header.get("NUMERO_DOC") or "").strip() or None,
        "client_code": (header.get("GCPCLI_CODE") or "").strip() or None,
        "title": (header.get("DESIG") or "").strip() or None,
        "lines": template_lines,
        "avertissements": warnings,
    }
