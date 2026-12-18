# Plan : installation en une commande et `doctor`

- **Statut :** phases 1 à 3 implémentées le 2026-12-18, phase 4 sauf le tag `v0.2.0` (attend l'accord du propriétaire)
- **Date :** 2026-12-18
- **Origine :** revue externe du 2026-12-18 (« pas clé en main », prérequis absents de l'Install)

## But

Sur l'ordinateur qui fait tourner nanobot :

1. **une seule commande**, qui installe et configure tout ce qui peut l'être sans l'utilisateur ;
2. **ce qui demande l'utilisateur** (mot de passe sudo ; accord Google seulement pour qui a choisi un plugin Google) se fait pendant cette même commande, au moment où c'est nécessaire, et nulle part ailleurs ;
3. une **vérification finale** qui dit ce qui marche et, pour chaque problème, la commande qui le corrige.

Ensuite, les réglages de chaque plugin peuvent aussi se faire sur Telegram, en parlant à l'agent (`extension_configure_*`, déjà en place).

## Décisions prises

- `setup` ne pose **aucune question à lui**. Seuls sudo (mot de passe) et, si l'utilisateur a choisi un plugin Google, Google (consentement dans le navigateur) interviennent, et `setup` annonce chacun avant de le déclencher. Tout le reste passe par des drapeaux et des valeurs par défaut sûres.
- `setup` **écrit lui-même** la config nanobot, bac à sable compris (`tools.exec.sandbox: "bwrap"`, `restrictToWorkspace: true`), après une copie de sauvegarde.
- **Aucun compte tiers n'est imposé.** Par défaut, `setup` n'active aucun plugin Google et n'en parle pas : l'installation se termine sans compte Google ni projet Google Cloud. Les plugins Google sont un choix explicite (`--plugins`), pour qui a déjà un compte et accepte de créer un client OAuth.
- `setup` **installe `bwrap`** s'il manque (voir l'étape 0 de la phase 2).
- Le **patch de contexte de tour est appliqué par `setup`**, jamais par l'agent. Aucun outil MCP ne modifie le code de nanobot.
- `doctor` est **un seul code exposé deux fois** : en ligne de commande, et comme outil MCP en lecture seule.

## Phase 1 : `doctor` (fait)

Implémenté dans `hostbroker/doctor.py`, testé dans `tests/test_doctor.py`. Écarts avec ce qui suit : sans `turn_file`, le patch est signalé `ok` (optionnel) ; une entrée MCP trouvée seulement par son nom (lanceur maison) donne un `warn`, faute de pouvoir vérifier la config qu'elle charge ; la vérification de version de nanobot utilise `turn_patch.TESTED_NANOBOT`.

En premier, parce que `setup` se termine en l'appelant, et parce que c'est le principal manque relevé par la revue.

**Module** `hostbroker/doctor.py`. Chaque vérification rend `{name, status: ok|warn|fail, detail, hint}`, le format des `check_prereqs` actuels plus un niveau `warn`. Le `hint` d'un échec est une commande à copier, pas une explication.

**Vérifications**

| Groupe | Vérifie |
|---|---|
| Système | `bwrap` présent **et qui fonctionne** : un essai `bwrap --unshare-all … /bin/true`. S'il échoue alors que le binaire existe, le message nomme la cause probable, la restriction AppArmor des user namespaces (`kernel.apparmor_restrict_unprivileged_userns = 1` sans profil pour `/usr/bin/bwrap`) |
| Broker | la config se lit ; config, plugins et dossiers hors de `untrusted_paths` et non modifiables par d'autres (réutilise le loader) ; `policy.toml` valide |
| nanobot | `tools.mcpServers.host` présent ; `command` est le Python de ce venv ; `--config` pointe vers cette config ; `toolTimeout` > 630 si `root_request` est actif ; `exec.sandbox == "bwrap"` ; `restrictToWorkspace` vrai ; `channels.telegram.inlineKeyboards` si `buttons = true` |
| Telegram | `env_file` lisible et en `0600` ; token présent ; `getMe` répond ; `chat_id` résolu (config ou `pairing.json`) |
| Patch de tour | si `turn_file` est défini : `turn_patch --check` passe et la version de `nanobot-ai` est celle visée. Si le patch manque, échec explicite : tout serait `when_unknown` |
| Plugins | pour chaque plugin actif, son `check_prereqs` (6 plugins en ont déjà un ; `extensions_meta._run_check_prereqs` sait les appeler) |
| Google | si `gmail`, `gmail_drafts` ou `calendar` est actif : client OAuth présent, fichiers de token présents, scopes exacts, refresh qui marche ; `warn` quand le token approche de ses 7 jours (appli en mode « Testing ») |

**Sorties**

- CLI `python -m hostbroker doctor [--config …] [--json] [--offline]`. Code de sortie : 0 si tout va bien, 1 en cas d'échec, 2 s'il n'y a que des avertissements. `--offline` saute `getMe` et le refresh Google.
- Outil MCP `broker_doctor`, effet `read`, toujours actif quand le broker tourne. Il rend un résumé court, que l'agent peut recopier sur Telegram.
- Jamais de secret dans la sortie : ni token, ni `chat_id` complet, ni contenu de `env_file`. Les chemins sont permis.

**Tests** (hermétiques, comme les autres) : un dossier nanobot factice avec des variantes de `config.json`, Telegram simulé, un paquet nanobot factice patché ou non (fixtures de `test_turn_patch.py`), des tokens Google factices expirés ou avec des scopes en trop, un `bwrap` factice qui réussit ou échoue.

## Phase 2 : `setup` (fait)

Implémenté dans `hostbroker/setup_cmd.py`, testé dans `tests/test_setup.py` et de bout en bout dans un `HOME` jetable (copie du paquet nanobot, faux token, `--no-restart`). Écarts avec ce qui suit : une étape **telegram** copie le token du bot de nanobot dans `<dir>/telegram.env` (0600) quand le broker ne le trouve pas ; une entrée MCP existante qui passe par un lanceur maison est laissée telle quelle ; les plugins avec un schéma `META` gérable vont dans `conf.d/`, les autres (`root`, `codetask`, plugins sans `META`) dans `[broker] plugins` ; un plugin qui empêche le broker de démarrer est retiré aussitôt. L'essai de bout en bout a révélé que la `policy.toml` d'`init` empêchait `calendar` de démarrer (`confirm` par défaut sur un outil sortant sans étape d'approbation propre) : corrigé en donnant aux quatre outils sortants déjà gardés par un code Telegram les règles d'`examples/policy.toml`.

```bash
~/.nanobot/venv/bin/pip install git+https://github.com/citizenu03bb/nanobot-host-broker && ~/.nanobot/venv/bin/python -m hostbroker setup
```

Avec des plugins choisis d'avance : `… setup --plugins root,file_send`. Les plugins Google (`gmail`, `gmail_drafts`, `calendar`) ne sont jamais activés par défaut.

**Étapes**, dans l'ordre. Chacune peut être relancée sans effet de bord.

0. **Prérequis système.** Si `bwrap` manque, `setup` détecte le gestionnaire de paquets (`apt`, `dnf`, `pacman`, `zypper`), affiche la commande exacte (`sudo apt install bubblewrap`), puis la lance avec `sudo`. C'est le seul moment où `setup` demande les droits root. Ensuite, `setup` fait le même essai que `doctor` : si `bwrap` est installé mais bloqué par AppArmor, `setup` s'arrête et affiche le correctif, sans toucher lui-même à la politique AppArmor. `--no-system` saute cette étape. Dans ce cas, ou si sudo est refusé, `setup` affiche la commande à lancer et s'arrête.
1. **Config broker** : comme `init` (`~/hostbroker` par défaut). Une config existante n'est jamais écrasée : seuls les fichiers manquants sont créés.
2. **Patch de tour** : `turn_patch --apply`, puis `turn_file` décommenté dans la config. Si la version de nanobot n'est pas celle visée, `setup` saute le patch, laisse `turn_file` commenté et le dit (sans patch, la politique fonctionne en mode global).
3. **Config nanobot** : copie `config.json.bak-<horodatage>`, puis fusion qui ne touche que `tools.mcpServers.host` (avec `toolTimeout` adapté aux plugins actifs), `tools.exec.sandbox` et `tools.exec.restrictToWorkspace`. L'écriture est atomique et les autres clés sont gardées telles quelles.
4. **Plugins** (`--plugins gmail,calendar,…`) : un `conf.d/<nom>.toml` par plugin, avec ses valeurs par défaut et les mêmes validations que `extension_configure_apply`. Sans l'option, seul `extensions` est actif et le choix peut se faire ensuite sur Telegram.
5. **Google** (phase 3), seulement si un plugin Google est demandé.
6. **Redémarrage du gateway** : `systemctl --user restart` sur l'unité du plugin `gateway` (`DEFAULT_UNIT`) si elle existe, sinon la commande à lancer est affichée. `--no-restart` saute cette étape.
7. **`doctor`**, puis un résumé de moins de 10 lignes : ce qui est fait, où est la sauvegarde, ce qui manque, et « Écris maintenant à ton bot : *montre-moi les extensions* ».

**Options** : `--dir`, `--nanobot-dir` (`~/.nanobot` par défaut), `--plugins`, `--google-client <fichier>`, `--no-system`, `--no-restart`, `--no-turn-patch`, `--dry-run` (montre ce qui serait fait et le diff de `config.json`, sans rien écrire ni lancer sudo).

**En cas d'échec** : arrêt à l'étape fautive, rappel de ce qui a déjà été fait et du chemin de la sauvegarde. Relancer `setup` reprend sans rien casser.

**Après une mise à jour de `nanobot-ai`** : relancer `setup`, qui réapplique le patch. `doctor` le signale, et `[plugins.gateway] check_turn_patch` le vérifie déjà après chaque redémarrage.

**Place de `init`** : il reste disponible pour qui veut tout faire à la main, et `setup` réutilise son code.

**Tests** : fusion de `config.json` (fichier absent, entrée `host` déjà présente, clés inconnues gardées, sauvegarde créée), idempotence (deux `setup` de suite produisent le même résultat), version de nanobot inattendue, `--dry-run` qui n'écrit rien et ne lance pas sudo, gestionnaire de paquets introuvable.

## Phase 3 : Google pendant `setup`, pour qui l'a choisi (fait)

Le consentement réel dans un navigateur n'a pas été testé de bout en bout (il demande le propriétaire) ; `auth.consent` est appelé tel quel, une fois par token manquant.

Cette phase ne concerne que l'utilisateur qui a demandé un plugin Google. Sans cela, `setup` ne mentionne Google nulle part, et `doctor` ne vérifie rien de Google.

L'utilisateur est devant l'ordinateur hôte, donc le flux actuel de `hostbroker.google.auth` convient tel quel : serveur sur `127.0.0.1`, redirection, PKCE. `setup` l'intègre au lieu de le laisser comme étape séparée.

1. **Client OAuth.** `setup` cherche `gmail-client.json` dans le dossier de config, ou le prend dans `--google-client <fichier>`. S'il manque, `setup` s'arrête à cette étape avec le lien vers `docs/google-client.md` : un guide pas à pas pour créer le client « Desktop app » et activer les API Gmail et Calendar. Relancer `setup` reprend ici.
2. **Profils à demander.** `setup` les déduit des plugins : `gmail` donne le token en lecture ; `gmail_drafts` et `calendar` donnent le token en écriture. Il n'y a rien à choisir.
3. **Consentement.** `setup` annonce « Le navigateur va s'ouvrir pour autoriser l'accès en lecture à Gmail », ouvre la page (`webbrowser`, donc `xdg-open`), attend la redirection et enregistre le token. Si aucun navigateur ne s'ouvre (session SSH), `setup` affiche le lien à ouvrir. Le refus de tout scope en trop reste en place.
4. **Les 7 jours.** Tant que l'appli Google reste en mode « Testing », le token expire au bout de 7 jours. `setup` le dit dans son résumé, et `doctor` avertit avant l'échéance. Pour renouveler : `python -m hostbroker.google.auth --config … --all`, ou relancer `setup`.

**Plus tard, en option :** un renouvellement depuis Telegram, pour ne pas avoir à revenir devant l'ordinateur chaque semaine. Le broker enverrait lui-même le lien d'autorisation sur Telegram, l'utilisateur recollerait l'adresse de la page finale, et le broker vérifierait `state` puis échangerait le code grâce au vérificateur PKCE et au secret client, que l'agent ne voit jamais. Ce n'est pas nécessaire pour l'installation.

## Phase 4 : documentation et version (fait, sauf le tag)

Section Install réécrite autour de `setup`, guide `docs/google-client.md`, version `0.2.0`. Le tag `v0.2.0` et le passage du README à une installation par tag attendent l'accord du propriétaire.

- Réécrire la section Install autour de `setup` : une commande, ce qu'elle va demander (sudo), puis `doctor`. Les plugins Google ont leur propre sous-section, présentée comme une option. La voie manuelle (`init`, édition à la main) passe dans une sous-section.
- Écrire `docs/google-client.md`.
- Taguer `v0.2.0` à la fin, et donner dans le README l'install par tag plutôt que par `main`.

## Questions ouvertes

1. Une appli Google « External » passée en « Production » sans validation garde-t-elle des refresh tokens au-delà de 7 jours avec les scopes Gmail (scopes « restricted ») ? Si oui, le guide devrait recommander ce passage, et le problème des 7 jours disparaît. À vérifier dans la documentation Google avant d'écrire le guide.
2. `setup` doit-il aussi installer le lanceur `examples/nanobot-bwrap`, qui coupe le réseau du bac à sable (section « Taking the network away from the sandbox ») ? Il demande lui aussi sudo, et pourrait se faire dans le même appel que `bwrap`. Proposition : oui, derrière `--no-network-sandbox` pour qui n'en veut pas.
3. **Courriel et agenda sans Google.** Aujourd'hui, seuls les plugins Google donnent le courriel et l'agenda. Des plugins IMAP (lecture), SMTP ou brouillon IMAP (écriture) et CalDAV serviraient tout le monde (Fastmail, Proton via Bridge, Nextcloud, fournisseurs d'accès, et Gmail aussi par mot de passe d'application) sans projet Google Cloud ni expiration à 7 jours. C'est hors de ce plan, mais c'est la vraie réponse au « pas de compte Google ».
4. **Le même problème avec Telegram.** Les approbations passent uniquement par Telegram (`core.telegram_send`), alors que nanobot gère d'autres canaux (Signal, Matrix, Discord, WhatsApp, e-mail…). Un utilisateur de nanobot sur Signal doit aujourd'hui créer un compte Telegram juste pour approuver. `approvals.request()` accepte déjà une fonction `send` : ouvrir les approbations aux autres canaux de nanobot est faisable, mais hors de ce plan. La file d'envoi de nanobot pourrait servir d'adaptateur unique (voir l'annexe). En attendant, le README doit dire clairement que Telegram est obligatoire.

## Annexe : la file d'envoi de nanobot comme canal d'approbation

Lu dans `nanobot-ai` 0.5.1 (build `2e1abce`), `nanobot/channels/outbox.py` et `channels/manager.py`, puis testé sur Telegram le 2026-12-18 (résultat en fin d'annexe).

**Fonctionnement**

- La file est un fichier SQLite, `<données nanobot>/delivery/outbox.sqlite3` (ici `~/.nanobot/delivery/outbox.sqlite3`), en `0600`, hors du workspace : l'agent, dans le bac à sable, ne peut pas la lire.
- Le gateway la relit toutes les 30 s (`RETRY_SECONDS`) et envoie chaque ligne `pending` par l'adaptateur du canal (`_send_once`). L'envoi ne passe pas par la boucle de l'agent : le message n'entre pas dans l'historique de la session.
- Une ligne contient un `OutboundMessage` sérialisé : `channel`, `chat_id`, `content`, `buttons` (générique : chaque adaptateur les affiche à sa façon), `media`, et un `delivery` (`run_id`, `session_key`, `session_generation`). Avec `session_generation` à `null`, la vérification de session est sautée.
- Après l'envoi, le texte est effacé de la base (`payload=NULL`, `PRAGMA secure_delete=ON`). Une ligne non envoyée expire au bout d'une heure.

**Ce que ça apporterait**

- Un seul adaptateur pour tous les canaux de nanobot. Le broker n'aurait plus aucun identifiant de canal à détenir, même pas le token Telegram.
- Les boutons et les pièces jointes passent par le même chemin : `file_send` pourrait en profiter.

**Limites**

1. **Interface interne.** Le format de la table et de `OutboundMessage` n'est pas documenté. La docstring dit qu'un seul gateway possède la base : un second écrivain est toléré par SQLite, mais pas prévu. Le risque est le même que pour le patch de tour : une mise à jour de nanobot peut tout casser. Il faudrait donc vérifier la version visée et ajouter un contrôle dans `doctor`.
2. **Délai.** Jusqu'à 30 s avant l'envoi, au lieu d'un envoi immédiat aujourd'hui.
3. **File bloquée.** `claim` attend que les messages plus anciens vers la même conversation soient partis : un message coincé retarde les approbations.
4. **Écho par canal.** La file ne change rien à la question de fond : sur Matrix, Signal ou Discord, l'adaptateur pourrait renvoyer à nanobot le message envoyé, et l'agent verrait le code. Il faut toujours une vérification par canal ; la file supprime seulement le code d'envoi propre à chaque canal.

**Test qui tranche** : insérer une ligne vers la conversation Telegram du propriétaire, vérifier qu'elle arrive en moins de 30 s, que le journal du gateway montre `status=sent`, et que le message n'apparaît pas dans l'historique de la session. Le même test sur un deuxième canal (Matrix ou Signal) vérifierait l'écho.

**Résultat sur Telegram (2026-12-18).** Une ligne écrite depuis un processus séparé avec les classes de nanobot (`DeliveryOutbox.record`, `session_generation=null`, `run_id` libre) :

- reçue sur le téléphone du propriétaire ;
- envoyée par le gateway en service 12 s après l'insertion, `status=sent` dans la base et dans le journal du gateway ;
- texte effacé de la base après l'envoi ;
- absente de l'historique : la révision et le nombre de messages des sessions Telegram n'ont pas bougé, et le marqueur du test ne se trouve ni dans `sessions.sqlite3` (`messages`, `history_entries`, `pending_inputs`, `checkpoints`, WAL compris) ni dans le workspace.

Sur Telegram, la file est donc un canal d'approbation valable : l'agent ne voit pas le message. Reste à faire le même test sur un canal qui pourrait renvoyer ses propres envois (Matrix ou Signal) avant d'ouvrir les approbations à d'autres canaux.
