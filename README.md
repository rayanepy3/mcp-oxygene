# MCP Oxygène — connecteur Claude pour l'ERP Oxygène (Memsoft)

Serveur MCP qui relie Claude (Claude Desktop) à l'**ERP Oxygène de Memsoft**, via le webservice SOAP
d'Oxygène. Une fois installé, on peut demander à Claude, en langage courant, de chercher dans Oxygène et
de préparer des devis complets à partir d'un besoin client.

## Ce que Claude peut faire

| Outil | Ce que Claude peut faire |
|---|---|
| `oxygen_test_connection` | Vérifier que la connexion au webservice Oxygène fonctionne, et lister les noms de ses opérations |
| `list_oxygen_operations` | Lister les opérations proposées par le webservice Oxygène du serveur, avec leurs paramètres (filtrable par mot) |
| `oxygen_read` | Appeler n'importe quelle opération de **lecture** du webservice (`Get…`, `ListeEtats`) : fiche client complète, modèle vide d'une table, pièces liées, motifs de refus… Les opérations qui écrivent sont refusées |
| `list_print_templates` | Lister les modèles d'impression Oxygène d'une table (devis par défaut) |
| `export_quote_pdf` | Exporter un devis en PDF avec un modèle d'impression Oxygène et l'enregistrer sur le poste (dossier `Documents\Oxygene PDF` par défaut). Ne modifie rien dans Oxygène |
| `read_oxygen_table` | Lire une table Oxygène en **lecture seule** (commandes, factures, livraisons, stock, historique d'un client…), avec filtre, choix des colonnes et 200 lignes au plus |
| `search_clients` | Chercher un client par nom, code client, SIRET ou ville (accents et majuscules ignorés, plusieurs mots possibles) |
| `get_client` | Afficher la fiche d'un client (coordonnées, adresse, SIRET, régime fiscal) et ses 10 derniers devis |
| `search_articles` | Chercher des articles dans le catalogue par code ou désignation, avec leur prix HT |
| `get_article` | Afficher le détail d'un article : prix HT, taux de TVA, texte descriptif long |
| `list_quotes` | Lister les devis, du plus récent au plus ancien, filtrés par client, par mots-clés ou par date |
| `get_quote` | Ouvrir un devis par son numéro : entête, chaque ligne (article, texte, quantité, prix) et totaux |
| `quote_as_template` | Reprendre un devis existant (client, objet, lignes, prix, remises, textes) pour le dupliquer, le corriger ou s'en servir de modèle |
| `search_quote_lines` | Retrouver dans les devis passés comment un produit ou une prestation a déjà été chiffré |
| `preview_quote` | Préparer un devis complet pour un client : articles, quantités, prix, remises par ligne, textes, TVA, totaux HT / TTC et date de validité. C'est un aperçu à valider : rien n'est encore enregistré dans Oxygène |
| `preview_quote_update` / `apply_quote_update` | **Modifier un devis existant** en gardant son numéro (lignes, quantités, prix, remises, objet), avec avant / après, sauvegarde du devis d'origine sur le poste et contrôle après écriture. Impossible sur un devis validé ou refusé |
| `prepare_quote_refusal` | Passer un devis en « refusé » avec un motif Oxygène (PRIX, SOLUTION, PLUSBESOIN…) |
| `prepare_quote_validation` | Valider définitivement un devis (accepté) |
| `prepare_quote_transformation` | Transformer un devis en commande, bon de livraison ou facture |
| `prepare_client_creation` / `prepare_client_update` | Créer une fiche client (avec famille, régime fiscal et adresse) ou modifier une fiche et son adresse principale (sauvegarde avant modification) |
| `confirm_oxygen_action` | Exécuter une action `prepare_…` après accord explicite de l'utilisateur |
| `diagnose_quote_update` | Diagnostic de l'envoi d'une modification, réservé aux devis dont l'objet contient « TEST CLAUDE » |
| `create_quote` | Enregistrer dans Oxygène le devis d'un aperçu validé, renvoyer son numéro et signaler tout écart entre les totaux d'Oxygène et ceux de l'aperçu |

Exemple de demande : « La mairie de X veut 4 bornes Wi-Fi et l'installation : prépare-moi un devis en
t'inspirant de nos devis Wi-Fi précédents. » Claude cherche le client, regarde les devis similaires, choisit
les articles du catalogue, présente l'aperçu, puis crée le devis dans Oxygène après validation.

Autres exemples :
- « Reprends le devis DE26000400 pour la boulangerie Muller, avec 6 bornes au lieu de 4 et 10 % de remise. »
  Claude reprend le devis (`quote_as_template`), applique les changements, présente l'aperçu puis crée un
  **nouveau** devis après validation. Le devis d'origine n'est jamais modifié.
- « Qu'est-ce que la mairie de X nous a déjà acheté cette année ? » (lecture des factures avec `read_oxygen_table`).

### Sécurités
- Les outils qui modifient Oxygène (`create_quote`, `apply_quote_update`, `confirm_oxygen_action`) sont
  désactivés tant que `OXYGEN_MCP_WRITE_ENABLED=true` n'est pas dans le `.env`.
- Toute écriture passe par un aperçu ou un résumé (`preview_…` / `prepare_…`), puis une confirmation explicite ;
  une action ne s'exécute qu'une fois. Les opérations d'écriture possibles sont une liste fermée (SetDevis,
  SetClient, SetAdresse, RefuseDevis, ValideDocument, TransformerDocument) : aucune suppression, aucune
  opération d'administration (`Sys…`, `SetTable`, `DeleteTableItem`, `Appliquer`).
- Avant de modifier un devis ou une fiche client, l'original est sauvegardé dans `Documents\Oxygene sauvegardes`.
- Une facture et une validation de devis sont définitives : Claude le rappelle avant de demander l'accord.
- `read_oxygen_table` ne fait que lire : les noms de table sont contrôlés et les filtres contenant `;`, `--`
  ou une commande SQL (`DELETE`, `UPDATE`, `INSERT`, `DROP`…) sont refusés.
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

## Premiers essais des écritures
Les formats des modifications ont été établis à partir des données réelles, mais chaque écriture doit être
essayée une première fois sur un élément sans enjeu : dupliquer un devis puis **modifier la copie**, refuser
ou transformer en commande un devis de test, créer un client de test. Ne pas faire le premier essai de
transformation sur une facture.

## Autoriser les écritures dans Oxygène
Une fois les aperçus validés en lecture seule, ajouter dans le `.env` :
```
OXYGEN_MCP_WRITE_ENABLED=true
```
puis redémarrer Claude Desktop.

## Mettre à jour
**Quitter d'abord complètement Claude Desktop** (sinon `uv sync` échoue : « fichier utilisé par un autre processus »), puis :
```powershell
cd $HOME\Documents\oxygen-mcp
git pull
uv sync
```
Sans Git sur le poste, remplacer `git pull` par le téléchargement de la dernière version (le `.env` n'est pas touché) :
```powershell
$zip = "$env:TEMP\mcp-oxygene.zip"
Invoke-WebRequest https://github.com/rayanepy3/mcp-oxygene/archive/refs/heads/main.zip -OutFile $zip
Expand-Archive $zip -DestinationPath "$env:TEMP\mcp-oxygene" -Force
Copy-Item "$env:TEMP\mcp-oxygene\mcp-oxygene-main\*" "$HOME\Documents\oxygen-mcp" -Recurse -Force
uv sync
```
puis relancer Claude Desktop.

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
| `OXYGEN_PDF_DIR` | Dossier où enregistrer les PDF exportés | `Documents\Oxygene PDF` |
| `OXYGEN_QUOTE_PDF_TEMPLATE` | Modèle d'impression utilisé par défaut pour les devis (voir `list_print_templates`) | vide |
| `OXYGEN_MCP_WRITE_ENABLED` | Autorise les écritures dans Oxygène (création et modification de devis, fiches client, refus, validation, transformation) | `false` |
| `OXYGEN_MCP_KEEP_SESSION` | Garde la session Oxygène ouverte entre deux demandes | `false` |
| `OXYGEN_ALLOW_INSECURE_HTTP` | Accepte une adresse `http://` (mot de passe en clair) | `false` |

## Tests
```powershell
uv run --extra test pytest
```
Les tests utilisent un faux webservice Oxygène : ils ne touchent jamais au vrai ERP.
