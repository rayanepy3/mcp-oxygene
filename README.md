# MCP Oxygène — connecteur Claude pour l'ERP Oxygène (Memsoft)

Serveur MCP qui relie Claude (Claude Desktop) à l'**ERP Oxygène de Memsoft**, via le webservice SOAP
d'Oxygène. Développé pour ARIS Informatique : la logique des devis est un portage direct de celle du
CRM ARIS (le XML envoyé à Oxygène est identique à celui du CRM).

## Ce que Claude peut faire

| Outil | Rôle | Écrit dans Oxygène ? |
|---|---|---|
| `oxygen_test_connection` | Vérifie la connexion au webservice | non |
| `search_clients` / `get_client` | Trouver un client, voir sa fiche et ses derniers devis | non |
| `search_articles` / `get_article` | Chercher dans le catalogue : prix, TVA, texte descriptif | non |
| `list_quotes` / `get_quote` | Lister les devis et lire leur contenu | non |
| `search_quote_lines` | Retrouver comment un produit a déjà été chiffré | non |
| `preview_quote` | Calculer un devis complet (aperçu) | **non** |
| `create_quote` | Créer dans Oxygène le devis validé | **oui**, seulement si autorisé |

### Sécurités
- `create_quote` est bloqué tant que `OXYGEN_MCP_WRITE_ENABLED=true` n'est pas dans le `.env`.
- Il exige un aperçu préalable (`preview_quote`) puis `confirm=True` ; un aperçu ne sert qu'une fois (pas de doublon).
- Les textes trop longs pour une ligne Oxygène (2 lignes de 48 caractères) sont répartis en lignes commentaire, sans rien perdre.
- La session Oxygène est fermée après chaque demande : aucune licence n'est occupée en permanence.
- Le fichier `.env` (identifiants) n'est jamais versionné (`.gitignore`).

## Installation sur un poste Windows

### 1. Prérequis
- **Claude Desktop** installé et connecté.
- **Git** et **uv**. Si `uv` n'est pas installé :
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```
  (fermer puis rouvrir PowerShell ensuite)
- Le poste doit pouvoir joindre le serveur Oxygène (réseau de l'entreprise ou VPN).

### 2. Récupérer le connecteur
```powershell
cd $HOME\Documents
git clone https://github.com/rayanepy3/mcp-oxygene.git oxygen-mcp
cd oxygen-mcp
uv sync
```

### 3. Créer le fichier `.env`
Copier `.env.example` en `.env`, puis remplir les valeurs `OXYGEN_*` (adresse du webservice Oxygène,
dossier, compte). Demander ces valeurs à l'administrateur d'Oxygène ; si le CRM interne est déjà connecté à
Oxygène, ses réglages `OXYGEN_*` portent les mêmes noms et peuvent être recopiés tels quels.

```powershell
Copy-Item .env.example .env
notepad .env
```

> De préférence, utiliser un **compte Oxygène dédié** à Claude plutôt que celui du CRM, pour que les
> connexions de Claude ne déconnectent pas le CRM.

Si le serveur Oxygène utilise un certificat d'une autorité interne et que la connexion échoue avec
`CERTIFICATE_VERIFY_FAILED`, placer le certificat racine de cette autorité dans le dossier et ajouter :
```
OXYGEN_CA_CERT_PATH=C:\Users\<utilisateur>\Documents\oxygen-mcp\certificat-racine.cer
```

### 4. Tester la connexion
```powershell
uv run python -c "from oxygen_mcp.config import OxygenConfig; from oxygen_mcp.client import OxygenClient; print(OxygenClient(OxygenConfig.from_env()).test_connection())"
```
Résultat attendu : `{'connexion': 'OK', 'dossier': '...', 'operations_disponibles': ...}`

### 5. Brancher le connecteur dans Claude Desktop
Ouvrir la configuration :
```powershell
notepad $env:APPDATA\Claude\claude_desktop_config.json
```
Ajouter l'entrée `oxygen` **à l'intérieur** de `"mcpServers"` (avec une virgule après le serveur précédent
s'il y en a un), en adaptant le chemin :
```json
{
  "mcpServers": {
    "oxygen": {
      "command": "uv",
      "args": ["--directory", "C:\\Users\\<utilisateur>\\Documents\\oxygen-mcp", "run", "oxygen-mcp"]
    }
  }
}
```
Enregistrer, **quitter complètement** Claude Desktop (icône près de l'horloge → Quitter) et le relancer.

### 6. Vérifier
Dans Claude : « montre-moi les 5 derniers devis Oxygène ».

## Autoriser la création de devis
Une fois les aperçus validés en lecture seule, ajouter dans le `.env` :
```
OXYGEN_MCP_WRITE_ENABLED=true
```
puis redémarrer Claude Desktop.

## Mettre à jour
```powershell
cd $HOME\Documents\oxygen-mcp
git pull
uv sync
```
puis redémarrer Claude Desktop.

## Réglages

| Variable | Rôle | Défaut |
|---|---|---|
| `OXYGEN_SERVICE_URL` | Adresse du webservice Oxygène | obligatoire |
| `OXYGEN_WSDL_URL` | Adresse du WSDL | obligatoire |
| `OXYGEN_FOLDER`, `OXYGEN_USERNAME`, `OXYGEN_PASSWORD` | Dossier et compte Oxygène | obligatoires |
| `OXYGEN_DATA_DIRECTORY`, `OXYGEN_KEYCODE`, `OXYGEN_APP_USERNAME` | Paramètres de connexion Oxygène | vides |
| `OXYGEN_DEFAULT_DEPOT_IDENT` | Dépôt utilisé sur les lignes de devis | `1` |
| `OXYGEN_QUOTE_VALIDITY_DAYS` | Validité si le dossier n'en définit pas | `10` |
| `OXYGEN_REQUEST_TIMEOUT_MS` | Délai maximum d'un appel | `30000` |
| `OXYGEN_CA_CERT_PATH` | Certificat racine à approuver en plus de Windows | vide |
| `OXYGEN_MCP_WRITE_ENABLED` | Autorise `create_quote` | `false` |
| `OXYGEN_MCP_KEEP_SESSION` | Garde la session Oxygène ouverte entre deux demandes | `false` |
| `OXYGEN_ALLOW_INSECURE_HTTP` | Accepte une adresse `http://` (mot de passe en clair) | `false` |

## Tests
```powershell
uv run --extra test pytest
```
Les tests utilisent un faux webservice Oxygène : ils ne touchent jamais au vrai ERP.
