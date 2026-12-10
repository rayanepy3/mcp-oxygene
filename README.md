# MCP Oxygène — connecteur Claude pour l'ERP Oxygène (Memsoft)

Serveur MCP qui relie Claude (Claude Desktop) à l'**ERP Oxygène de Memsoft**, via le webservice SOAP
d'Oxygène. Une fois installé, on peut demander à Claude, en langage courant, de chercher dans Oxygène et
de préparer des devis complets à partir d'un besoin client.

## Ce que Claude peut faire

| Outil | Ce que Claude peut faire |
|---|---|
| `oxygen_test_connection` | Vérifier que la connexion au webservice Oxygène fonctionne |
| `search_clients` | Chercher un client par nom, code client, SIRET ou ville (accents et majuscules ignorés, plusieurs mots possibles) |
| `get_client` | Afficher la fiche d'un client (coordonnées, adresse, SIRET, mode de règlement) et ses 10 derniers devis |
| `search_articles` | Chercher des articles dans le catalogue par code ou désignation, avec leur prix HT |
| `get_article` | Afficher le détail d'un article : prix HT, taux de TVA, texte descriptif long |
| `list_quotes` | Lister les devis, du plus récent au plus ancien, filtrés par client, par mots-clés ou par date |
| `get_quote` | Ouvrir un devis par son numéro : entête, chaque ligne (article, texte, quantité, prix) et totaux |
| `search_quote_lines` | Retrouver dans les devis passés comment un produit ou une prestation a déjà été chiffré |
| `preview_quote` | Préparer un devis complet pour un client : articles, quantités, prix, textes, TVA, totaux HT / TTC et date de validité. C'est un aperçu à valider : rien n'est encore enregistré dans Oxygène |
| `create_quote` | Enregistrer dans Oxygène le devis d'un aperçu validé, et renvoyer son numéro |

Exemple de demande : « La mairie de X veut 4 bornes Wi-Fi et l'installation : prépare-moi un devis en
t'inspirant de nos devis Wi-Fi précédents. » Claude cherche le client, regarde les devis similaires, choisit
les articles du catalogue, présente l'aperçu, puis crée le devis dans Oxygène après validation.

### Sécurités
- `create_quote` est le **seul** outil qui modifie Oxygène. Il est désactivé tant que
  `OXYGEN_MCP_WRITE_ENABLED=true` n'est pas dans le `.env`.
- Il exige un aperçu préalable (`preview_quote`) validé par l'utilisateur ; un aperçu ne sert qu'une fois (pas de doublon).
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
dossier, compte). Ces valeurs sont à demander à l'administrateur d'Oxygène.

```powershell
Copy-Item .env.example .env
notepad .env
```

> De préférence, utiliser un **compte Oxygène dédié** à Claude, pour que ses connexions ne déconnectent
> pas un autre logiciel ou utilisateur qui se sert du même compte.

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
