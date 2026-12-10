"""Outils SOAP / XML pour le webservice Oxygène.

Portage Python de backend/src/modules/integrations/oxygen/oxygen.soap.ts et
oxygen.dataset.ts du CRM ARIS (même comportement, mêmes formats).
"""

from __future__ import annotations

import re
from xml.sax.saxutils import escape as _sax_escape

DEFAULT_SOAP_NAMESPACE = "http://tempuri.org/"

Row = dict[str, str]


class OxygenError(Exception):
    """Erreur générique Oxygène."""


class OxygenSoapFaultError(OxygenError):
    def __init__(self, message: str, fault_code: str | None = None):
        super().__init__(message)
        self.fault_code = fault_code


class OxygenTransportError(OxygenError):
    """Le webservice n'a pas pu être joint ou a répondu de façon inattendue."""


class OxygenAuthError(OxygenError):
    """Login Oxygène refusé."""


class OxygenBusinessError(OxygenError):
    def __init__(self, operation: str, code: str, label: str):
        super().__init__(f"{operation} refusé par Oxygène [{code}] : {label}")
        self.operation = operation
        self.code = code
        self.label = label


def escape_xml(value: str) -> str:
    return _sax_escape(value, {'"': "&quot;", "'": "&apos;"})


def decode_xml_entities(value: str) -> str:
    return (
        value.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .replace("&amp;", "&")
    )


def normalize_namespace(namespace: str | None) -> str:
    trimmed = (namespace or "").strip()
    if not trimmed:
        return DEFAULT_SOAP_NAMESPACE
    return trimmed if trimmed.endswith("/") else trimmed + "/"


def extract_wsdl_namespace(xml: str) -> str:
    match = re.search(r"<(?:\w+:)?definitions\b[^>]*\btargetNamespace=[\"']([^\"']+)[\"']", xml, re.I)
    return normalize_namespace(match.group(1) if match else None)


def extract_wsdl_operations(xml: str) -> list[str]:
    names = re.findall(r"<(?:\w+:)?operation\s+name=[\"']([^\"']+)[\"']", xml, re.I)
    seen: list[str] = []
    for name in names:
        if name not in seen:
            seen.append(name)
    return seen


def build_envelope(namespace: str, operation: str, parameters: dict[str, str | int | float]) -> str:
    body = "".join(f"<{name}>{escape_xml(str(value))}</{name}>" for name, value in parameters.items())
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        f'<soap:Body><{operation} xmlns="{escape_xml(normalize_namespace(namespace))}">{body}</{operation}></soap:Body>'
        "</soap:Envelope>"
    )


def _tag_content(xml: str, local_name: str) -> str | None:
    name = re.escape(local_name)
    pattern = rf"<(?:[\w.-]+:)?{name}\b[^>]*>([\s\S]*?)</(?:[\w.-]+:)?{name}\s*>"
    match = re.search(pattern, xml, re.I)
    return match.group(1) if match else None


def _unwrap_cdata(value: str) -> str:
    trimmed = value.strip()
    match = re.match(r"^<!\[CDATA\[([\s\S]*)\]\]>$", trimmed, re.I)
    return match.group(1) if match else trimmed


def extract_operation_result(xml: str, operation: str) -> str:
    fault = _tag_content(xml, "Fault")
    if fault:
        message = decode_xml_entities((_tag_content(fault, "faultstring") or "").strip() or "Erreur SOAP Oxygène.")
        code = (_tag_content(fault, "faultcode") or "").strip() or None
        raise OxygenSoapFaultError(message, code)

    raw = _tag_content(xml, f"{operation}Result")
    if raw is None:
        raise OxygenTransportError(f"Réponse SOAP invalide : {operation}Result est absent.")
    unwrapped = _unwrap_cdata(raw)
    return decode_xml_entities(unwrapped) if "&lt;" in unwrapped else unwrapped


def result_code(xml: str) -> str:
    tag = _tag_content(xml, "Result")
    if tag is not None:
        return decode_xml_entities(tag).strip()
    return re.sub(r"<[^>]+>", "", decode_xml_entities(xml)).strip()


def is_not_identified(xml: str) -> bool:
    return result_code(xml).upper() == "E_NOTIDENTIFIED"


def business_error(xml: str) -> tuple[str, str] | None:
    """Refus métier Oxygène : <ERROR><CODE>..</CODE><LIB>..</LIB></ERROR>."""
    match = re.search(r"<ERROR\b[^>]*>([\s\S]*?)</ERROR>", xml, re.I)
    if not match:
        return None
    block = match.group(1)
    code = re.search(r"<CODE\b[^>]*>([\s\S]*?)</CODE>", block, re.I)
    lib = re.search(r"<LIB\b[^>]*>([\s\S]*?)</LIB>", block, re.I)
    return (
        decode_xml_entities(code.group(1)).strip() if code else "UNKNOWN",
        decode_xml_entities(lib.group(1)).strip() if lib else "Erreur métier Oxygène sans libellé",
    )


def dataset_rows(xml: str, table: str) -> list[Row]:
    """Lignes de données d'un NewDataSet (le schéma XSD qui précède est ignoré)."""
    dataset_match = re.search(r"<(?:[\w.-]+:)?NewDataSet\b[^>]*>([\s\S]*?)</(?:[\w.-]+:)?NewDataSet\s*>", xml, re.I)
    dataset = dataset_match.group(1) if dataset_match else xml
    name = re.escape(table)
    row_pattern = re.compile(rf"<(?:[\w.-]+:)?{name}\b[^>]*>([\s\S]*?)</(?:[\w.-]+:)?{name}\s*>", re.I)
    field_pattern = re.compile(r"<(?:[\w.-]+:)?([A-Za-z_][\w.-]*)\b[^>]*>([\s\S]*?)</(?:[\w.-]+:)?\1\s*>", re.I)

    rows: list[Row] = []
    for row_match in row_pattern.finditer(dataset):
        row: Row = {}
        for field in field_pattern.finditer(row_match.group(1)):
            raw = _unwrap_cdata(field.group(2))
            row[field.group(1)] = decode_xml_entities(re.sub(r"<[^>]+>", "", raw)).strip()
        rows.append(row)
    return rows


def first_row(xml: str, table: str) -> Row | None:
    rows = dataset_rows(xml, table)
    return rows[0] if rows else None


def filter_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def wsdl_operation_parameters(xml: str, operation: str) -> list[str]:
    name = re.escape(operation)
    match = re.search(
        rf"<(?:[\w.-]+:)?element\b[^>]*\bname=[\"']{name}[\"'][^>]*>[\s\S]*?</(?:[\w.-]+:)?element\s*>",
        xml,
        re.I,
    )
    if not match:
        return []
    params = re.findall(r"<(?:[\w.-]+:)?element\b[^>]*\bname=[\"']([^\"']+)[\"'][^>]*/?\s*>", match.group(0), re.I)
    return [p for p in params if p.lower() != operation.lower()]


_TECHNICAL = re.compile(r"^(NOK|KO|BADRESULT|E_BADRESULT|E_[A-Z0-9_:-]+|(ERROR|ERREUR)(\s|:|$).*)$")


def is_technical_text(value: str) -> bool:
    normalized = re.sub(r"\s+", " ", value.strip().upper())
    return not normalized or bool(_TECHNICAL.match(normalized))


def decode_xml_text(value: str) -> str:
    value = re.sub(r"&#x([0-9a-f]+);", lambda m: chr(int(m.group(1), 16)), value, flags=re.I)
    value = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), value)
    return decode_xml_entities(value)


def parse_number(value: str | None) -> float | None:
    if value is None or value.strip() == "":
        return None
    try:
        return float(value.replace(",", "."))
    except ValueError:
        return None
