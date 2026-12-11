"""Configuration du connecteur Oxygène, lue depuis les variables d'environnement / le fichier .env.

Voir .env.example pour la liste des variables OXYGEN_*.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REQUIRED_SETTINGS = (
    "OXYGEN_SERVICE_URL",
    "OXYGEN_WSDL_URL",
    "OXYGEN_FOLDER",
    "OXYGEN_USERNAME",
    "OXYGEN_PASSWORD",
)


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "oui", "on"}


def _int(value: str | None, default: int) -> int:
    try:
        return int(str(value).strip()) if value not in (None, "") else default
    except ValueError:
        return default


class OxygenConfigError(Exception):
    """Configuration incomplète ou invalide."""


@dataclass(frozen=True)
class OxygenConfig:
    service_url: str
    wsdl_url: str
    folder: str
    username: str
    password: str
    data_directory: str = ""
    keycode: str = ""
    app_username: str = ""
    soap_namespace: str = ""
    timeout_seconds: float = 30.0
    default_depot_ident: str = "1"
    quote_validity_days: int = 10
    write_enabled: bool = False
    keep_session: bool = False
    allow_insecure_http: bool = False
    ca_cert_path: str = ""
    pdf_dir: str = ""
    quote_pdf_template: str = ""

    @classmethod
    def from_env(cls, env_file: str | os.PathLike[str] | None = None) -> "OxygenConfig":
        if env_file:
            load_dotenv(env_file, override=False)
        else:
            # .env à côté du projet (dossier parent de src/), puis dossier courant.
            project_env = Path(__file__).resolve().parents[2] / ".env"
            if project_env.exists():
                load_dotenv(project_env, override=False)
            load_dotenv(override=False)

        missing = [name for name in REQUIRED_SETTINGS if not os.getenv(name, "").strip()]
        if missing:
            raise OxygenConfigError(
                "Paramètres Oxygène manquants dans le fichier .env : " + ", ".join(missing)
            )

        timeout_ms = _int(os.getenv("OXYGEN_REQUEST_TIMEOUT_MS"), 30_000)
        config = cls(
            service_url=os.environ["OXYGEN_SERVICE_URL"].strip(),
            wsdl_url=os.environ["OXYGEN_WSDL_URL"].strip(),
            folder=os.environ["OXYGEN_FOLDER"].strip(),
            username=os.environ["OXYGEN_USERNAME"].strip(),
            password=os.environ["OXYGEN_PASSWORD"],
            data_directory=os.getenv("OXYGEN_DATA_DIRECTORY", "").strip(),
            keycode=os.getenv("OXYGEN_KEYCODE", "").strip(),
            app_username=os.getenv("OXYGEN_APP_USERNAME", "").strip(),
            soap_namespace=os.getenv("OXYGEN_SOAP_NAMESPACE", "").strip(),
            timeout_seconds=max(5.0, timeout_ms / 1000),
            default_depot_ident=os.getenv("OXYGEN_DEFAULT_DEPOT_IDENT", "1").strip() or "1",
            quote_validity_days=max(0, min(365, _int(os.getenv("OXYGEN_QUOTE_VALIDITY_DAYS"), 10))),
            write_enabled=_bool(os.getenv("OXYGEN_MCP_WRITE_ENABLED"), False),
            keep_session=_bool(os.getenv("OXYGEN_MCP_KEEP_SESSION"), False),
            allow_insecure_http=_bool(os.getenv("OXYGEN_ALLOW_INSECURE_HTTP"), False),
            ca_cert_path=os.getenv("OXYGEN_CA_CERT_PATH", "").strip().strip('"'),
            pdf_dir=os.getenv("OXYGEN_PDF_DIR", "").strip().strip('"'),
            quote_pdf_template=os.getenv("OXYGEN_QUOTE_PDF_TEMPLATE", "").strip().strip('"'),
        )
        config.validate()
        return config

    @property
    def pdf_directory(self) -> Path:
        """Dossier où enregistrer les PDF (défaut : Documents\\Oxygene PDF)."""
        return Path(self.pdf_dir).expanduser() if self.pdf_dir else Path.home() / "Documents" / "Oxygene PDF"

    @property
    def backup_directory(self) -> Path:
        """Sauvegardes prises avant chaque modification dans Oxygène (devis, fiches client)."""
        return self.pdf_directory.parent / "Oxygene sauvegardes"

    def validate(self) -> None:
        if self.ca_cert_path and not Path(self.ca_cert_path).expanduser().is_file():
            raise OxygenConfigError(f"OXYGEN_CA_CERT_PATH : fichier introuvable ({self.ca_cert_path}).")
        for name, url in (("OXYGEN_SERVICE_URL", self.service_url), ("OXYGEN_WSDL_URL", self.wsdl_url)):
            lowered = url.lower()
            if not (lowered.startswith("https://") or lowered.startswith("http://")):
                raise OxygenConfigError(f"{name} doit commencer par https:// (valeur actuelle invalide).")
            if lowered.startswith("http://") and not self.allow_insecure_http:
                raise OxygenConfigError(
                    f"{name} est en http:// : le mot de passe Oxygène transiterait en clair. "
                    "Utilise l'adresse https://, ou mets OXYGEN_ALLOW_INSECURE_HTTP=true si le service "
                    "n'est joignable qu'en http sur le réseau local."
                )
