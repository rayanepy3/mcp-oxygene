"""Client du webservice SOAP Oxygène.

Opérations utilisées : Login / LogoutImmediate, lectures GetTable / GetPieceInfos / GetTauxTVA / GetParametresDossier /
GetArticleTexte, et écriture SetDevis.

Gestion de session : par défaut, chaque appel d'outil ouvre une session Oxygène puis la ferme
(LogoutImmediate), pour ne pas garder une licence occupée ni gêner les autres utilisateurs.
"""

from __future__ import annotations

import logging
import ssl
import threading
import time
from contextlib import contextmanager
from typing import Iterator

import httpx

from oxygen_mcp.config import OxygenConfig
from oxygen_mcp.soap import (
    OxygenAuthError,
    OxygenBusinessError,
    OxygenTransportError,
    Row,
    build_envelope,
    business_error,
    dataset_rows,
    decode_xml_text,
    extract_operation_result,
    extract_wsdl_namespace,
    extract_wsdl_operations,
    filter_literal,
    first_row,
    is_not_identified,
    is_technical_text,
    normalize_namespace,
    result_code,
    wsdl_operation_parameters,
    oxygen_refusal,
    wsdl_operations_detail,
    xml_to_records,
)
from oxygen_mcp.text import article_text_from_row, normalize_article_text, search_rows

logger = logging.getLogger(__name__)

CATALOG_CACHE_SECONDS = 5 * 60
PDF_TIMEOUT_SECONDS = 90
PDF_POLL_SECONDS = 1.5

# Opérations de lecture qu'un outil générique peut appeler : rien qui écrive, supprime ou administre Oxygène.
READ_ONLY_EXTRA = {"ListeEtats", "SessionActive"}

# Seules écritures que le connecteur sait faire (toujours après aperçu et confirmation de l'utilisateur).
WRITE_OPERATIONS = {"SetDevis", "SetDevisTest", "SetClient", "SetAdresse", "SetContactClient", "ValideDocument", "RefuseDevis",
                    "TransformerDocument"}


def is_read_only_operation(name: str) -> bool:
    return (name.startswith("Get") and len(name) > 3 and name[3].isupper()) or name in READ_ONLY_EXTRA


class OxygenWriteDisabledError(Exception):
    """Écriture demandée alors que OXYGEN_MCP_WRITE_ENABLED n'est pas activé."""


def build_ssl_context(config: OxygenConfig) -> ssl.SSLContext:
    """Certificats de confiance du système (magasin Windows, où sont installées les autorités internes de l'entreprise),
    plus le certificat racine indiqué dans OXYGEN_CA_CERT_PATH s'il y en a un."""
    try:
        import truststore

        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # truststore indisponible : certificats par défaut de Python
        context = ssl.create_default_context()
    if config.ca_cert_path:
        from pathlib import Path

        path = Path(config.ca_cert_path).expanduser()
        data = path.read_bytes()
        if b"-----BEGIN" in data:
            context.load_verify_locations(cafile=str(path))
        else:  # certificat .cer au format binaire (DER)
            context.load_verify_locations(cadata=data)
    return context


class OxygenClient:
    def __init__(self, config: OxygenConfig, http: httpx.Client | None = None):
        self.config = config
        self._http = http or httpx.Client(
            timeout=config.timeout_seconds, follow_redirects=True, verify=build_ssl_context(config)
        )
        self._namespace: str | None = config.soap_namespace and normalize_namespace(config.soap_namespace) or None
        self._wsdl_xml: str | None = None
        self._authenticated = False
        self._lock = threading.RLock()
        self._depth = 0
        self._cache: dict[str, tuple[float, list[Row]]] = {}

    # ------------------------------------------------------------------ transport

    def _discover(self) -> str:
        if self._wsdl_xml is None:
            try:
                response = self._http.get(self.config.wsdl_url, headers={"Accept": "text/xml, application/xml"})
            except httpx.HTTPError as exc:
                hint = ""
                if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                    hint = (" Le certificat du serveur n'est pas reconnu : indique le certificat racine de l'autorité interne "
                            "dans OXYGEN_CA_CERT_PATH (voir README).")
                raise OxygenTransportError(f"Impossible de joindre le WSDL Oxygène ({exc}).{hint}") from exc
            if response.status_code >= 400:
                raise OxygenTransportError(f"Le WSDL Oxygène a répondu avec le statut HTTP {response.status_code}.")
            self._wsdl_xml = response.text
            if not self._namespace:
                self._namespace = extract_wsdl_namespace(self._wsdl_xml)
        return self._wsdl_xml

    def _get_namespace(self) -> str:
        if not self._namespace:
            self._discover()
        return self._namespace or normalize_namespace(None)

    def _invoke(self, operation: str, parameters: dict[str, str | int | float]) -> str:
        namespace = self._get_namespace()
        envelope = build_envelope(namespace, operation, parameters)
        try:
            response = self._http.post(
                self.config.service_url,
                content=envelope.encode("utf-8"),
                headers={
                    "Accept": "text/xml, application/xml",
                    "Content-Type": "text/xml; charset=utf-8",
                    "SOAPAction": f'"{normalize_namespace(namespace)}{operation}"',
                },
            )
        except httpx.HTTPError as exc:
            raise OxygenTransportError(f"Échec réseau pendant l'appel Oxygène {operation} ({exc.__class__.__name__}).") from exc
        xml = response.text
        if response.status_code >= 400 and "Fault" not in xml:
            raise OxygenTransportError(f"Le webservice Oxygène a répondu HTTP {response.status_code} pendant {operation}.")
        return extract_operation_result(xml, operation)

    # ------------------------------------------------------------------ session

    def _login(self) -> None:
        xml = self._invoke("Login", {
            "utilisateur": self.config.username,
            "motdepasse": self.config.password,
            "dossier": self.config.folder,
            "repdonnees": self.config.data_directory,
            "keycode": self.config.keycode,
            "utilisateuroxygene": self.config.app_username,
        })
        code = result_code(xml)
        if code.upper() != "OK":
            self._authenticated = False
            raise OxygenAuthError(f"Connexion à Oxygène refusée : {code or 'réponse vide'}.")
        self._authenticated = True

    def _logout(self) -> None:
        if not self._authenticated:
            self._http.cookies.clear()
            return
        try:
            self._invoke("LogoutImmediate", {})
        except Exception as exc:  # la déconnexion ne doit jamais masquer le résultat de l'outil
            logger.warning("Déconnexion Oxygène incomplète : %s", exc)
        finally:
            self._authenticated = False
            self._http.cookies.clear()

    @contextmanager
    def session(self) -> Iterator["OxygenClient"]:
        """Ouvre (si besoin) une session Oxygène pour la durée d'un appel d'outil."""
        with self._lock:
            self._depth += 1
            try:
                yield self
            finally:
                self._depth -= 1
                if self._depth == 0 and not self.config.keep_session:
                    self._logout()

    def close(self) -> None:
        with self._lock:
            self._logout()
            self._http.close()

    def _read(self, operation: str, parameters: dict[str, str | int | float]) -> str:
        with self.session():
            if not self._authenticated:
                self._login()
            xml = self._invoke(operation, parameters)
            if not is_not_identified(xml):
                return xml
            # Session expirée côté Oxygène : une reconnexion puis un seul nouvel essai.
            self._authenticated = False
            self._login()
            return self._invoke(operation, parameters)

    # ------------------------------------------------------------------ lectures

    def test_connection(self) -> dict:
        with self.session():
            operations = extract_wsdl_operations(self._discover())
            self._authenticated = False
            self._login()
            return {
                "connexion": "OK",
                "dossier": self.config.folder,
                "operations_disponibles": len(operations),
                "operations": operations,
            }

    def list_operations(self) -> list[dict]:
        """Opérations proposées par le webservice Oxygène de ce serveur (lecture du WSDL, sans connexion)."""
        return wsdl_operations_detail(self._discover())

    def get_table(self, table: str, filter_expr: str = "", database: str = "GESCOM") -> list[Row]:
        try:
            xml = self._read("GetTable", {"database": database, "table": table, "filter": filter_expr})
        except Exception:
            if filter_expr:
                raise
            # Certaines installations exigent une clause WHERE explicite.
            xml = self._read("GetTable", {"database": database, "table": table, "filter": "1=1"})
        return dataset_rows(xml, table)

    def _cached_table(self, table: str) -> list[Row]:
        key = f"{table}|{self.config.folder}"
        cached = self._cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        rows = self.get_table(table)
        self._cache[key] = (time.monotonic() + CATALOG_CACHE_SECONDS, rows)
        return rows

    def invalidate_cache(self, table: str | None = None) -> None:
        if table is None:
            self._cache.clear()
        else:
            self._cache.pop(f"{table}|{self.config.folder}", None)

    def find_one(self, table: str, field: str, value: str) -> Row | None:
        value = (value or "").strip()
        if not value:
            return None
        rows = self.get_table(table, f"{field}={filter_literal(value)}")
        return rows[0] if rows else None

    def search_customers(self, query: str, limit: int = 20) -> list[Row]:
        try:
            rows = self._cached_table("GCPCLI")
        except Exception:
            tokens = [t for t in query.split() if t]
            clauses = " AND ".join(
                f"(CODE LIKE {filter_literal('%' + t + '%')} OR DESIG LIKE {filter_literal('%' + t + '%')})"
                for t in tokens
            )
            rows = self.get_table("GCPCLI", clauses) if clauses else []
        return search_rows(rows, query, ("CODE", "DESIG", "SIRET", "VILLE"), limit)

    def search_articles(self, query: str, limit: int = 30) -> list[Row]:
        try:
            rows = self._cached_table("GCPARTIC")
        except Exception:
            tokens = [t for t in query.split() if t]
            clauses = " AND ".join(
                f"(CODE LIKE {filter_literal('%' + t + '%')} OR DESIG LIKE {filter_literal('%' + t + '%')})"
                for t in tokens
            )
            rows = self.get_table("GCPARTIC", clauses) if clauses else []
        return search_rows(rows, query, ("CODE", "DESIG"), limit)

    def quote_headers(self, customer_code: str | None = None) -> list[Row]:
        if customer_code:
            return self.get_table("GCPEDEV", f"GCPCLI_CODE={filter_literal(customer_code.strip())}")
        return self._cached_table("GCPEDEV")

    def get_piece(self, ident: str) -> str:
        return self._read("GetPieceInfos", {"table": "GCPEDEV", "IDENT": ident.strip()})

    def get_vat_rate(self, vat_ident: str) -> float:
        xml = self._read("GetTauxTVA", {"IDENT": vat_ident.strip()})
        row = first_row(xml, "WEBS_TXTVA")
        try:
            return float((row or {}).get("TAUX", "").replace(",", "."))
        except ValueError as exc:
            raise ValueError(f"Taux de TVA Oxygène introuvable pour l'identifiant {vat_ident}.") from exc

    def get_folder_parameters(self) -> Row:
        xml = self._read("GetParametresDossier", {})
        row = first_row(xml, "WEBS_PARA")
        if not row:
            raise ValueError("Paramètres du dossier Oxygène introuvables.")
        return row

    def get_article_long_text(self, ident: str | None, code: str | None) -> str | None:
        """Texte descriptif long d'un article (GCPARTIC puis GetArticleTexte), ou None."""
        if code:
            try:
                direct = article_text_from_row(self.find_one("GCPARTIC", "CODE", code))
                if direct:
                    return direct
            except Exception:
                pass

        attempts: list[dict[str, str]] = []
        try:
            names = wsdl_operation_parameters(self._discover(), "GetArticleTexte")
            if names:
                params: dict[str, str] = {}
                unsupported = False
                for name in names:
                    key = "".join(ch for ch in name.lower() if ch.isalnum())
                    if "ident" in key and ident:
                        params[name] = ident
                    elif ("code" in key or "ref" in key) and code:
                        params[name] = code
                    elif "article" in key and len(names) == 1 and (ident or code):
                        params[name] = ident or code or ""
                    else:
                        unsupported = True
                if params and not unsupported:
                    attempts.append(params)
        except Exception:
            pass
        if ident:
            attempts.append({"IDENT": ident})
        if code:
            attempts.extend([{"CODE": code}, {"code": code}])

        seen: set[str] = set()
        for params in attempts:
            key = repr(sorted(params.items()))
            if key in seen:
                continue
            seen.add(key)
            try:
                raw = decode_xml_text(self._read("GetArticleTexte", params)).strip()
                if raw and not is_technical_text(raw):
                    text = normalize_article_text(raw)
                    if text:
                        return text
            except Exception:
                continue
        return None

    def read_operation(self, operation: str, parameters: dict[str, str]) -> dict | str:
        """Appelle une opération de LECTURE du webservice (Get…, ListeEtats) et renvoie le résultat structuré."""
        operation = (operation or "").strip()
        if not is_read_only_operation(operation):
            raise ValueError(
                f"{operation!r} n'est pas une opération de lecture autorisée (seules Get… et ListeEtats le sont)."
            )
        known = {o["operation"]: o["parametres"] for o in wsdl_operations_detail(self._discover())}
        if operation not in known:
            raise ValueError(f"L'opération {operation} n'existe pas sur ce webservice Oxygène.")
        unknown = [k for k in parameters if k not in known[operation]]
        if unknown:
            raise ValueError(f"Paramètres inconnus pour {operation} : {', '.join(unknown)}. Attendus : {', '.join(known[operation]) or 'aucun'}.")
        params = {name: str(parameters.get(name, "")) for name in known[operation]}
        xml = self._read(operation, params)
        error = business_error(xml)
        if error:
            raise OxygenBusinessError(operation, error[0], error[1])
        return xml_to_records(xml)

    def print_templates(self, table: str, mode: str = "PIECE") -> dict | str:
        return xml_to_records(self._read("ListeEtats", {"table": table, "mode": mode}))

    def export_pdf(self, table: str, ident: str, template: str, mode: str = "PIECE") -> bytes:
        """Imprime une pièce en PDF via ImprimerPdfBegin / ImprimerPdfEnd et renvoie le contenu du PDF."""
        import base64
        import binascii

        with self.session():
            token = decode_xml_text(self._read("ImprimerPdfBegin", {
                "table": table, "mode": mode, "pathetat": template, "IDENT": ident.strip(),
            })).strip()
            token = result_code(token) if token.startswith("<") else token
            if not token or is_technical_text(token):
                raise ValueError(f"Oxygène n'a pas lancé l'impression PDF : {token or 'réponse vide'}.")
            deadline = time.monotonic() + PDF_TIMEOUT_SECONDS
            last = ""
            while True:
                raw = self._read("ImprimerPdfEnd", {"tokenfilename": token}).strip()
                last = raw
                candidate = result_code(raw) if raw.startswith("<") else raw
                try:
                    data = base64.b64decode(candidate, validate=False)
                except (binascii.Error, ValueError):
                    data = b""
                if data.startswith(b"%PDF"):
                    return data
                if time.monotonic() > deadline:
                    raise ValueError(f"Le PDF n'est pas prêt après {PDF_TIMEOUT_SECONDS} s. Dernière réponse d'Oxygène : {last[:200]}")
                time.sleep(PDF_POLL_SECONDS)

    # ------------------------------------------------------------------ écriture

    def write(self, operation: str, parameters: dict[str, str | int], invalidate: tuple[str, ...] = (),
              raise_on_refusal: bool = True) -> str:
        """Écriture dans Oxygène (liste fermée d'opérations). Lève une erreur si Oxygène refuse."""
        if operation not in WRITE_OPERATIONS:
            raise ValueError(f"Écriture {operation} non autorisée par le connecteur.")
        if not self.config.write_enabled:
            raise OxygenWriteDisabledError(
                "Les écritures dans Oxygène sont désactivées. "
                "Mets OXYGEN_MCP_WRITE_ENABLED=true dans le fichier .env du connecteur pour les autoriser."
            )
        with self.session():
            if not self._authenticated:
                self._login()
            try:
                xml = self._invoke(operation, parameters)
            except OxygenTransportError as exc:
                raise OxygenTransportError(
                    f"Échec réseau pendant {operation} : l'opération a peut-être été faite quand même. "
                    "Vérifie dans Oxygène avant de relancer."
                ) from exc
            if is_not_identified(xml):
                self._authenticated = False
                self._login()
                xml = self._invoke(operation, parameters)
                if is_not_identified(xml):
                    raise OxygenAuthError(f"{operation} refusé (session Oxygène non identifiée) même après reconnexion.")
            for table in invalidate:
                self.invalidate_cache(table)
            refusal = oxygen_refusal(xml)
            # Constaté : juste après RefuseDevis, la même session relit encore l'ancien état. Nouvelle session
            # pour toute relecture qui suit une écriture.
            self._logout()
            if refusal and raise_on_refusal:
                raise OxygenBusinessError(operation, "REFUS", refusal)
            return xml

    def set_devis(self, xml_value: str) -> str:
        if not self.config.write_enabled:
            raise OxygenWriteDisabledError(
                "La création de devis dans Oxygène est désactivée. "
                "Mets OXYGEN_MCP_WRITE_ENABLED=true dans le fichier .env du connecteur pour l'autoriser."
            )
        with self.session():
            if not self._authenticated:
                self._login()
            try:
                xml = self._invoke("SetDevis", {"value": xml_value, "ctrl": 0})
            except OxygenTransportError as exc:
                raise OxygenTransportError(
                    "Échec réseau pendant SetDevis : le devis a peut-être été créé quand même. "
                    "Vérifie dans Oxygène (liste des devis) avant de relancer."
                ) from exc
            if is_not_identified(xml):
                # Session refusée avant toute écriture : reconnexion et un seul nouvel essai.
                self._authenticated = False
                self._login()
                xml = self._invoke("SetDevis", {"value": xml_value, "ctrl": 0})
                if is_not_identified(xml):
                    raise OxygenAuthError("SetDevis a été refusé (session Oxygène non identifiée) même après reconnexion.")
            error = business_error(xml)
            if error:
                raise OxygenBusinessError("SetDevis", error[0], error[1])
            self.invalidate_cache("GCPEDEV")
            return xml
