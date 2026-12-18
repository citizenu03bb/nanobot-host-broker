# Plan : installation en une commande et `doctor`

- **Statut :** plan validé dans ses grandes lignes, non implémenté
- **Date :** 2026-12-18
- **Origine :** revue externe du 2026-12-18 (« pas clé en main », prérequis absents de l'Install)

## But

Un utilisateur qui n'a que son téléphone doit pouvoir installer le broker :

1. **une seule ligne** collée dans un shell (SSH depuis Termux, Termius…) ;
2. **tout le reste sur Telegram**, en parlant à son agent, avec les codes d'approbation habituels ;
3. une **vérification finale** lisible sur le téléphone, qui dit ce qui marche et quoi corriger.

L'étape shell est incompressible. L'agent est dans le bac à sable : il ne peut ni installer le broker dans le venv de nanobot, ni modifier `~/.nanobot/config.json`. C'est le broker lui-même qui lui donne accès à l'hôte.

## Décisions prises

- `setup` ne pose **aucune question** : drapeaux et valeurs par défaut sûres. Répondre à des questions par SSH sur un clavier de téléphone est pénible.
- `setup` **écrit lui-même** la config nanobot, bac à sable compris (`tools.exec.sandbox: "bwrap"`, `restrictToWorkspace: true`), après une copie de sauvegarde. Éditer du JSON sur un téléphone n'est pas réaliste.
- Le **patch de contexte de tour est appliqué par `setup`**, jamais par l'agent. Aucun outil MCP ne modifie le code de nanobot.
- `doctor` est **un seul code exposé deux fois** : en ligne de commande, et comme outil MCP en lecture seule.

## Phase 1 : `doctor`

En premier, parce que `setup` se termine en l'appelant, et parce que c'est le principal manque relevé par la revue.

**Module** `hostbroker/doctor.py`. Chaque vérification rend `{name, status: ok|warn|fail, detail, hint}`, le format des `check_prereqs` actuels plus un niveau `warn`.

**Vérifications**

| Groupe | Vérifie |
|---|---|
| Broker | la config se lit ; config, plugins et dossiers hors de `untrusted_paths` et non modifiables par d'autres (réutilise le loader) ; `policy.toml` valide |
| nanobot | `tools.mcpServers.host` présent ; `command` est le Python de ce venv ; `--config` pointe vers cette config ; `toolTimeout` > 630 si `root_request` est actif ; `exec.sandbox == "bwrap"` ; `restrictToWorkspace` vrai ; `channels.telegram.inlineKeyboards` si `buttons = true` |
| Telegram | `env_file` lisible et en `0600` ; token présent ; `getMe` répond ; `chat_id` résolu (config ou `pairing.json`) |
| Patch de tour | si `turn_file` est défini : `turn_patch --check` passe et la version de `nanobot-ai` est celle visée. Si le patch manque, échec explicite : tout serait `when_unknown` |
| Plugins | pour chaque plugin actif, son `check_prereqs` (6 plugins en ont déjà un ; `extensions_meta._run_check_prereqs` sait les appeler) |
| Google | si `gmail`, `gmail_drafts` ou `calendar` est actif : fichiers de token présents, scopes exacts, refresh qui marche ; `warn` sur l'âge du token quand l'appli est en mode « Testing » (expiration à 7 jours) |

**Sorties**

- CLI `python -m hostbroker doctor [--config …] [--json] [--offline]`. Code de sortie : 0 si tout va bien, 1 en cas d'échec, 2 s'il n'y a que des avertissements. `--offline` saute `getMe` et le refresh Google.
- Outil MCP `broker_doctor`, effet `read`, toujours actif quand le broker tourne. Il rend un résumé court, que l'agent recopie sur Telegram.
- Jamais de secret dans la sortie : ni token, ni `chat_id` complet, ni contenu de `env_file`. Les chemins sont permis.

**Tests** (hermétiques, comme les autres) : un dossier nanobot factice avec des variantes de `config.json`, Telegram simulé, un paquet nanobot factice patché ou non (fixtures de `test_turn_patch.py`), des tokens Google factices expirés ou avec des scopes en trop.

## Phase 2 : `setup`

```bash
~/.nanobot/venv/bin/pip install git+https://github.com/citizenu03bb/nanobot-host-broker && ~/.nanobot/venv/bin/python -m hostbroker setup
```

**Étapes**, dans l'ordre. Chacune peut être relancée sans effet de bord.

1. **Config broker** : comme `init` (`~/hostbroker` par défaut). Une config existante n'est jamais écrasée : seuls les fichiers manquants sont créés.
2. **Patch de tour** : `turn_patch --apply`, puis `turn_file` décommenté dans la config. Si la version de nanobot n'est pas celle visée, `setup` saute le patch, laisse `turn_file` commenté et le dit (sans patch, la politique fonctionne en mode global).
3. **Config nanobot** : copie `config.json.bak-<horodatage>`, puis fusion qui ne touche que `tools.mcpServers.host` (avec `toolTimeout` adapté aux plugins actifs), `tools.exec.sandbox` et `tools.exec.restrictToWorkspace`. L'écriture est atomique et les autres clés sont gardées telles quelles.
4. **Plugins** (option `--plugins gmail,calendar,…`) : un `conf.d/<nom>.toml` par plugin, avec ses valeurs par défaut et les mêmes validations que `extension_configure_apply`. Sans l'option, seul `extensions` est actif et le choix se fait ensuite sur Telegram.
5. **Redémarrage du gateway** : `systemctl --user restart` sur l'unité du plugin `gateway` (`DEFAULT_UNIT`) si elle existe, sinon la commande à lancer est affichée. `--no-restart` saute cette étape.
6. **`doctor`**, puis un résumé de moins de 10 lignes : ce qui est fait, où est la sauvegarde, ce qui manque, et « Écris maintenant à ton bot : *montre-moi les extensions* ».

**Options** : `--dir`, `--nanobot-dir` (`~/.nanobot` par défaut), `--plugins`, `--no-restart`, `--no-turn-patch`, `--dry-run` (montre le diff de `config.json` sans écrire).

**En cas d'échec** : arrêt à l'étape fautive, rappel de ce qui a déjà été fait et du chemin de la sauvegarde. Relancer `setup` reprend sans rien casser.

**Après une mise à jour de `nanobot-ai`** : relancer `setup`, qui réapplique le patch. `doctor` le signale, et `[plugins.gateway] check_turn_patch` le vérifie déjà après chaque redémarrage.

**Place de `init`** : il reste disponible pour qui veut tout faire à la main, et `setup` réutilise son code.

**Tests** : fusion de `config.json` (fichier absent, entrée `host` déjà présente, clés inconnues gardées, sauvegarde créée), idempotence (deux `setup` de suite produisent le même résultat), version de nanobot inattendue, `--dry-run` qui n'écrit rien.

## Phase 3 : Google depuis le téléphone

Aujourd'hui `hostbroker.google.auth` ouvre un serveur sur `127.0.0.1` et attend la redirection (avec PKCE). Ça ne marche que depuis un navigateur sur la même machine, et il faut le refaire chaque semaine tant que l'appli Google reste en mode « Testing ».

**Flux par Telegram**

1. `google_auth_start(profile)` (`read`, `write` ou `all`) : le broker crée `state` et le vérificateur PKCE, les garde dans `state_dir`, et **envoie lui-même** le lien d'autorisation au propriétaire sur Telegram. L'agent reçoit seulement « lien envoyé ».
2. Le propriétaire ouvre le lien et accepte. La page finale (`http://127.0.0.1/…`) échoue, mais son adresse contient `code` et `state`.
3. Le propriétaire colle cette adresse dans la conversation. L'agent appelle `google_auth_finish(url)`.
4. Le broker vérifie `state` (une seule fois, valable 10 minutes) et échange le code avec son secret client et le vérificateur, que l'agent n'a jamais vus. Il refuse tout scope en trop, comme aujourd'hui, puis confirme sur Telegram avec le compte Google obtenu.

**Pourquoi l'agent peut voir passer le code** : sans le vérificateur PKCE ni le secret client, il ne peut pas l'échanger. Et sans le `state`, envoyé uniquement sur Telegram, il ne peut pas faire accepter un code venant d'un autre compte.

**Ce qui reste à la main** : créer le client OAuth « Desktop app » dans Google Cloud Console. Un guide pas à pas pour mobile (`docs/google-client.md`) explique aussi le piège des 7 jours. Le JSON du client est donné à `setup --google-client <fichier>` pendant l'étape shell.

**Gain au passage** : le renouvellement hebdomadaire se fait depuis le téléphone, plus besoin d'une session de bureau.

## Phase 4 : documentation et version

- Réécrire la section Install autour du parcours « une commande, puis Telegram ». La voie manuelle (`init`, édition à la main) passe dans une sous-section.
- Ajouter un encadré « Depuis un téléphone » : SSH, la ligne à coller, les premières phrases à écrire au bot.
- Taguer `v0.2.0` à la fin, et donner dans le README l'install par tag plutôt que par `main`.

## Questions ouvertes

1. Le secret du client Google peut-il passer par Telegram, donc par la conversation de l'agent ? Google considère que le secret d'une appli « Desktop » n'est pas vraiment secret, mais le plan le garde pour l'instant dans l'étape shell.
2. `google_auth_finish` doit-il demander en plus un code d'approbation ? La vérification de `state` suffit contre un code venu d'ailleurs. Un code d'approbation protégerait d'un appel lancé par l'agent sans demande du propriétaire, mais sans le lien, l'agent n'a de toute façon rien à finir.
3. `setup` doit-il installer `bwrap` s'il manque, via agent-sudo, ou seulement le signaler ? Proposition : le signaler (`doctor` échoue) et donner la commande.
