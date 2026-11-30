# Provider-Key über authz aus dem Hauptkonto verwalten — Umsetzungsplan (Handoff)

> **Status (2026-07-26):** Ebene-1-De-Risk am Source **abgeschlossen**, Daemon-**Patch gebaut
> + auf der VM deployed** (`bidengine/order.go` Bid-Sources `{grant,balance}`, verhaltensneutral
> bis ein Grant existiert; Backup unter `/usr/local/bin/provider-services.pre-authz-2026-07-26.bak`).
> Ergebnisse + offene Live-Bestätigung: siehe `AUTHZ-DERISK.md` → „✅ ERGEBNIS". Regler-Semantik
> geklärt: **revolvierend** (max. gleichzeitig gebundene ABA). **Zweiter Blocker gefunden UND
> gefixt (2026-07-26):** der Provider (v0.14.2) konnte EVM-Pubkeys
> (`/cosmos.evm.crypto.v1.ethsecp256k1.PubKey`) nicht lesen → cert/account-querier scheiterte an
> EVM-Wallet-Tenants (= alle Desktop-User; Workload-Seite, nicht das Sponsoring). Fix: `cosmos/evm
> v0.5.1` + `evmcryptocodec.RegisterInterfaces` in `cmd/.../root.go` (analog `chain/app/evm.go`),
> integriert in `scripts/10-build-provider.sh`, gebaut + deployed. Verifiziert: Fehler 45/s→0, das
> Hauptkonto-Lease (EVM-Wallet) deployt jetzt sauber (`deploy complete`). Backups auf der VM:
> `/usr/local/bin/provider-services.pre-authz-2026-07-26.bak` (pristine) + `…pre-evm-2026-07-26.bak`.
> **Desktop-„Max ABA"-Baustein GEBAUT + verifiziert (2026-07-26):** Cosmos-SIGN_MODE_DIRECT-
> Signierpfad in der EVM-only-Wallet (`desktop/src/cosmos.ts` neu — eigener Mini-Protobuf,
> keine neue Dep; `wallet.ts`/`net.ts`/`main.ts` erweitert; Host-Tab „Hosting budget"-Karte).
> Encoding gegen echtes Chain-Proto dekodiert + `ethsecp256k1.VerifySignature`→true bewiesen
> (Go-Harness, ohne Mittel). User aktiviert Sponsoring jetzt per App-Button.
> Erstellt 2026-07-25 nach tiefer Investigation. Alle Fakten unten sind am echten
> Code / an der Live-Chain verifiziert (mit Datei:Zeile).

## Ziel (vom User bestätigt)

Der Compute-Provider soll aus **einer** Wallet (dem Hauptkonto) verwaltet werden.
Bid-Deposit von **5 ABA pro Bid bleibt** (Anti-Sybil; wird später beim Öffnen des
Provider-Markts evtl. durch Allowlist/Stake ersetzt — nicht Teil dieses Plans).

**UX-Vertrag (hart):**
- Nutzer verwaltet **nur eine Wallet** (Hauptkonto). Kein sichtbarer zweiter Key.
- Einziger Regler: **„Max ABA fürs Hosting" (bzw. max. gleichzeitige Bids × 5 ABA)**
  = das authz-**SpendLimit**.
- Alles andere (Operator-Key, Funding, ggf. Sweep) unsichtbar/automatisch.
- „Widerrufen"-Button (revoke authz) = Kill-Switch.

## Die Akteure & Adressen

| Rolle | Adresse | Anm. |
|---|---|---|
| **Hauptkonto** (User, Console-Login, Mining) | `abakos1cy93rz4spyy4n84hmklclvc7ay9dk8kf37u725` | mining 83,5% Anteil; NICHT als Provider registriert |
| **Aktueller Provider-Key** (auto-generiert beim Setup) | `abakos13ftaxt2fahuywhdqw6aszche2epfngcsnw5u5r` | einziger registrierter Provider, host_uri `provider.abakos.ai:8443`, hält ~240 ABA Lease-Einnahmen |
| Escrow-Modul | `abakos14pphss726thpwws3yc458hggufynm9x756c7x9` | zahlt bei WithdrawLease |
| fee_collector / Treasury / Burn | siehe Explorer ROLES | Settlement-Split-Ziele |

**Woher der „komische" Provider-Key kommt:** `scripts/20-register-provider.sh` macht
`abakosd keys add provider` wenn der Key `provider` fehlt → generiert einen frischen
Zufalls-Key (`abakos13ftaxt2…`) und registriert damit den Provider. Unabhängig von der
Hauptwallet. Kommt aus dem manuellen CLI-Setup (nicht aus der Desktop-App — die macht
nur `systemctl start abakos-provider`, siehe `desktop/src-tauri/src/provider.rs`).

## Verifizierte Chain-Mechanik (der native Enabler)

Die Chain unterstützt **gesponserte Bid-Deposits mit Spend-Limit nativ** — das ist der
Hebel für das ganze Modell:

- `chain/x/market/handler/server.go:103` — `CreateBid` ruft
  `ms.keepers.Escrow.AuthorizeDeposits(ctx, msg)`.
- `chain/x/escrow/keeper/keeper.go:205-320` — `AuthorizeDeposits`: der Bid-Deposit hat
  ein Feld **`Deposit.Sources`**:
  - `SourceBalance` → Deposit aus der Balance des Bid-Signers (= Provider selbst).
  - **`SourceGrant`** → Deposit von einem **Granter (Sponsor)**, der dem Provider
    (grantee) eine `DepositAuthorization` erteilt hat. Zeile 231:
    `authzKeeper.GetGranteeGrantsByMsgType(ctx, owner /*=provider*/, msgTypeUrl, cb(granter,...))`,
    zieht das Deposit vom **granter**, dekrementiert dessen SpendLimit
    (`TryAccept`, `SaveGrant`), Depositor = `granter` (Zeile 318).
  - `case *mtypes.MsgCreateBid:` ist explizit behandelt (Zeile 270) → **Bid-Deposits
    können gesponsert werden.**
- Der authz-Typ: `chain-sdk/go/node/escrow/v1/authz.go` — `DepositAuthorization` mit
  `SpendLimit`/`SpendLimits` und **`Scopes`** (`DepositScopeBid = 2`,
  `DepositScopeDeployment = 1`; siehe `authz.pb.go`). `TryAccept` (Zeile ~52) behandelt
  `MsgCreateBid` und prüft/dekrementiert das Limit. `MsgTypeURL()` = `MsgAccountDeposit`
  (deshalb `GetGranteeGrantsByMsgType` mit diesem TypeURL).
- `MsgCreateBid.GetSigners()` = **der Provider (Owner)** (`chain-sdk/go/node/market/v1beta5/msgs.go:60`).
- Market-Params (live): `bid_min_deposit = 0,5 ABA` (500000 uaba), `order_max_bids = 20`.
  Provider-Config `ABA_BID_DEPOSIT = 5 ABA` (überzahlt freiwillig 10×; könnte auf 0,5 runter).

**Wichtig:** Die Chain kann das schon. Offen ist nur, ob der **Daemon** (provider-services
v0.14.2, vanilla) `Deposit.Sources = [SourceGrant]` setzt bzw. authz-exec-wrappt. Tut er
per Default nicht — siehe „Zwei Ebenen".

## Design — zwei Ebenen

### Ebene 1 — Sponsor-Modell (klein, nutzt die native Mechanik)
- **Operator-Key = Provider-Owner** (bleibt der Daemon-Key auf der VM, signiert Bids).
- **Hauptkonto = Sponsor (Granter):** erteilt dem Operator eine
  `DepositAuthorization(scope=bid, spend_limit = X ABA)`.
- Der Daemon setzt auf seinen Bids `Deposit.Sources = [SourceGrant]` → **5-ABA-Deposits
  werden aus dem Hauptkonto gezogen, gedeckelt durch X.**
- Operator-Key hält **0 ABA** (Deposit gesponsert + Gas ist 0 auf Abakos).
- **Rest-Gap:** Lease-**Einnahmen** gehen weiter an den Operator (= Provider-Owner) →
  brauchen einen **Sweep** aufs Hauptkonto (Akash hat keine Provider-Withdraw-Address).
- **Patch-Umfang:** klein — Daemon muss nur `Sources=[SourceGrant]` auf MsgCreateBid setzen
  (ein Feld), statt Default `SourceBalance`. Prüfen, ob v0.14.2 das Feld überhaupt kennt
  (Versions-Mismatch: chain = market v1beta5 mit `Sources`; v0.14.2 evtl. älter → der
  abakos-sdkutil-Patch in `scripts/10-build-provider.sh` könnte relevant sein).

### Ebene 2 — Voll-authz (Owner = Hauptkonto, Einnahmen direkt heim; größerer Patch)
- Provider **unter dem Hauptkonto registrieren** (`MsgCreateProvider --from hauptwallet`, einmal, kalt).
- Daemon (Operator-Key) **wrappt** MsgCreateBid/MsgCloseBid/MsgWithdrawLease/cert-msgs in
  `authz.MsgExec`, ausgeführt **im Namen des Hauptkontos**. Hauptkonto erteilt dem Operator
  generisches authz (bzw. DepositAuthorization) für diese Msg-Typen.
- Ergebnis: Provider-Identität = Hauptkonto, **Deposits UND Einnahmen aufs Hauptkonto**,
  Operator hält nichts, **kein Sweep**. Sauberste Endform.
- **Patch-Umfang:** groß — provider-services Bid-Engine forken, sodass sie MsgExec-wrappt
  und das Hauptkonto als Owner behandelt. `GetSigners(MsgCreateBid)=provider` heißt: der
  bare Bid müsste vom Owner signiert sein; via MsgExec signiert der Operator die Hülle und
  authz autorisiert. Muss end-to-end getestet werden (siehe De-Risking).

**Empfehlung:** Ebene 1 zuerst (native, kleiner Patch, löst das Kapital-/Hot-Key-Problem
sofort) + Sweep. Ebene 2 als „Einnahmen direkt heim"-Upgrade, wenn Ebene 1 steht.
Der UX-Vertrag ist bei BEIDEN identisch (eine Wallet, ein Limit-Regler) — der Unterschied
ist nur intern (Sweep ja/nein, Owner operator/haupt).

## De-Risking ZUERST (bevor Code) — je 1–3 CLI-Befehle

Diese Tests klären, welche Ebene ohne Patch geht. Auf der Provider-VM (dort liegen die
Keys) bzw. mit Testkeys:

1. **Sponsor-Deposit (Ebene 1):** Hauptkonto erteilt `DepositAuthorization(bid, limit=20 ABA)`
   an den Operator; dann einen Bid mit `Sources=[SourceGrant]` absetzen (manuell via
   `abakosd tx market bid create … --deposit-source grant` falls die CLI das kann, sonst
   raw). Prüfen: Deposit wird vom Hauptkonto gezogen, Grant-SpendLimit sinkt. → wenn ja,
   ist Ebene 1 nur „Daemon setzt Sources=grant".
2. **authz-exec Bid (Ebene 2):** Hauptkonto = registrierter Provider; Grant an Operator;
   `abakosd tx authz exec <wrapped MsgCreateBid> --from operator`. Prüfen: Chain akzeptiert,
   Bid erscheint mit provider=Hauptkonto. → wenn ja, ist der Daemon-Patch „nur" MsgExec-Wrap.
3. **CLI-Fähigkeiten prüfen:** `abakosd tx market bid create --help` (gibt es ein
   `--deposit`/`--sources`-Flag?), `abakosd tx authz grant --help` (unterstützt es den
   akash `DepositAuthorization`-Typ oder nur generic?). Ggf. Grant per JSON/`--generic`.

## Umsetzungs-Checkliste (nach De-Risking)

**Chain:** unterstützt beides schon (nichts zu tun), außer man will `bid_min_deposit`
senken (Gov-Param-Change; Sandbox-Voting 10 min).

**provider-services (auf der VM gebaut, `scripts/10-build-provider.sh`, akash v0.14.2):**
- Ebene 1: Bid-Deposit `Sources=[SourceGrant]` setzen. Erst prüfen ob v0.14.2 das Feld hat.
- Ebene 2: MsgExec-Wrapping der Markt-Txs + Owner=Hauptkonto. Fork nötig; Build via
  scripts/10 (Go 1.22+, klont github.com/akash-network/provider @ v0.14.2, `git reset --hard`).
- Achtung: `provider.yaml` hat aktuell nur `from: PROVIDER_ADDRESS`. Für Ebene 2 braucht es
  einen Owner-≠-Signer-Split (neues Feld/Flag).

**provider-compute Scripts (`scripts/20-register-provider.sh`, `config/network.sh`):**
- Neuer Flow: Operator-Key erzeugen (versteckt), Provider registrieren (Ebene1: unter
  Operator; Ebene2: unter Hauptkonto), Grant-Command generieren, Daemon mit Operator starten.
- Sweep-Timer (Ebene 1): systemd-Timer auf der VM, `abakosd tx bank send operator hauptkonto <bal> …`
  täglich. Vorlage schreiben.

**Desktop-App (`desktop/`):**
- `src-tauri/src/provider.rs` / `main.rs`: neue Commands — Operator-Key-Status, Grant
  erstellen/widerrufen, „max ABA"-Wert. (Key-Erzeugung läuft auf der VM, nicht in der App —
  App zeigt nur Status + signiert den Grant aus der Hauptwallet.)
- `src/net.ts` + `src/host.ts`: Host-Tab-UI — „Provider = deine Hauptadresse", Regler
  „Max ABA fürs Hosting" (= SpendLimit), Button „Hosting aktivieren" (signiert
  DepositAuthorization-Grant aus Hauptwallet), „Widerrufen". Operator-Key NICHT anzeigen.
- Grant signieren: die Wallet baut `MsgGrant` mit `DepositAuthorization{Scopes:[bid],
  SpendLimits: X}` — braucht die akash-authz-Proto-Typen im App-Signing-Pfad (prüfen ob
  vorhanden, sonst wie bei anderen Msgs registrieren; vgl. net.ts EVM_SYS/amino).
- Release nach `console-deploy-flow`-Memory (3 Versions-Files, signieren, latest.json per
  separatem upload + verify — GH-Release-latest.json-Falle beachten!).

**Explorer (`abakos-site/src/explorer.body.html`):**
- Registrierte Provider-Adressen labeln (`Compute provider`), analog ROLES/loadModuleAccounts.
  Provider-Liste: `GET rest.abakos.ai/akash/provider/v1beta4/providers`.

## Umgebung / Zugang (WICHTIG)

- **Provider-VM** = Marlons **lokale VMware-Linux-VM** (k3s + `abakos-provider` systemd unit),
  erreichbar nur über SSH-Reverse-Tunnel als `provider.abakos.ai:8443`. **Ich (Assistant)
  komme NICHT an die VM-Keyring.** Provider-Key + Sweep + Daemon-Build laufen dort → der
  User führt VM-Befehle aus, ich liefere Scripts + Schritt-für-Schritt.
- **Validator** = `root@217.154.169.211` (abakosd, hermes, agent, stratum). Chain-Builds hier
  (`/root/abakos-build/chain`, PATH+=/usr/local/go/bin). Hier laufen KEINE Provider-Keys.
- **Hauptwallet-Key** hat nur der User (Desktop-Wallet). Grants signiert der User.
- REST/RPC: `rest.abakos.ai`, `rpc.abakos.ai`, `evm-rpc.abakos.ai` (CORS `*`).
- chain-id `abakos-sandbox-1`, keyring-backend `file` auf der VM.

## Offene Fragen für die neue Session
1. Kennt provider-services v0.14.2 das `Deposit.Sources`-Feld (market v1beta5)? Falls nicht,
   was macht der abakos-sdkutil-Patch? → entscheidet, ob Ebene 1 trivial oder auch Fork.
2. Akzeptiert Akashs market-ante ein `authz.MsgExec(MsgCreateBid)` (Ebene 2)? Test 2 oben.
3. Unterstützt die abakosd-CLI `DepositAuthorization`-Grants nativ, oder muss man den Grant
   als JSON/generic bauen? (`abakosd tx authz grant --help`).
4. Kann/soll man `bid_min_deposit` als Zwischenschritt senken (weniger gebundenes Kapital),
   auch wenn der Markt vorerst Single-Operator permissioned ist?

## Kontext-Verweise (Memory)
- `ibc-noble-bridge.md` — Provider-/Lease-/Settlement-Details, Explorer-ROLES.
- `console-deploy-flow.md` — Desktop-Release-Flow (latest.json-Falle!), Validator-Build,
  Settlement-Fee 3%=1/1/1, Provider-VM-Tunnel-Warnung.

---

# UPDATE — Umsetzungs-Session 2 (Code-Investigation abgeschlossen)

Alle offenen Code-Fragen am Source verifiziert. Zwei Ergebnisse, die den Plan ändern:

### 1. Chain + CLI können ALLES nativ → Ebene 1 ohne Code de-risk-bar
- `SourceGrant`-Bid: `chain/x/escrow/keeper/keeper.go:206-327` (MsgCreateBid explizit, Depositor=granter).
- Grant nativ per CLI: `abakosd tx authz grant <op> deposit --scope bid --spend-limit <uaba>`
  (`chain-sdk/go/cli/authz_tx.go:83-125`). **Kein JSON/generic nötig** (war offene Frage #3).
- Gesponserter Bid nativ per CLI: `abakosd tx market bid create --deposit-sources grant`
  (`chain-sdk/go/cli/market_tx.go:44-107`, `utils.go:93-136`, Flag-Default `{grant,balance}`).
- Grant-Wert steckt in `SpendLimits` (Plural); `SpendLimit` (Singular) MUSS 0 sein
  (`authz.go:87,151-159`). Scope `bid`=2. Revoke-TypeURL = der von `MsgAccountDeposit`.
- → **De-Risk-Runbook geschrieben: `provider-compute/AUTHZ-DERISK.md`** (Tests A–E, VM).
- Einziger echter Gap bleibt der **Daemon** (v0.14.2 vanilla, Bid-Engine ungepatcht,
  `systemd/provider-services.service` startet mit `--bid-deposit` OHNE `--deposit-sources`).
  Test D im Runbook klärt: Config-Flag vs. Bid-Engine-Patch.
- **Offen live:** `SpendLimit` revolvierend (max. gleichzeitig) vs. kumulativ (Gesamt-Budget,
  Nachladen). Code deutet auf **kumulativ** — Test C2 bestätigt. Ändert die Regler-Semantik.

### 2. KORREKTUR zum Desktop-Grant: die Wallet hat KEINEN Cosmos-Signing-Pfad
Der ursprüngliche Plan (oben, „Grant signieren … wie andere Msgs registrieren") nahm einen
vorhandenen Cosmos/Amino-Signing-Pfad an. **Den gibt es nicht.** `desktop/src/wallet.ts`
`sendAba()` signiert eine **EVM-Tx** (`ethers.signTransaction` → `eth_sendRawTransaction`,
chain 9721); Cosmos wird nur **lesend** genutzt (`net.ts`: Balance/History via REST). Kein
cosmjs, kein SIGN_MODE_DIRECT, kein Protobuf-Tx-Bau. Ein `DepositAuthorization`-Grant ist eine
Cosmos-SDK-authz-Msg und kann NICHT als EVM-Tx gehen.
- **Konsequenz:** Der In-App-Grant ist ein eigener Baustein, kein UI-Add-on. **Empfohlener
  Weg:** Cosmos-`SIGN_MODE_DIRECT` in TS bauen — die generierten Protos existieren schon
  (`chain-sdk/ts/src/generated/protos/akash/escrow/v1/authz.ts`,
  `.../cosmos/authz/v1beta1/tx.ts`, `.../akash/base/deposit/v1/deposit.ts`), secp256k1-Signatur
  über den vorhandenen ethers-Signer, Pubkey-Any = ethermint `ethsecp256k1`, Broadcast via
  REST `/cosmos/tx/v1beta1/txs` (bestehende `netPost`-Bridge). Kein schwerer Dep nötig.
- **Erste Aufgabe dieses Bausteins:** exakten Pubkey-`@type` der Chain bestimmen — via
  `GET rest.abakos.ai/cosmos/auth/v1beta1/accounts/<mainaddr>` den `pub_key.@type` lesen
  (ethermint `/ethermint.crypto.v1.ethsecp256k1.PubKey` vs. cosmos-evm-Variante). Braucht
  Live-Chain → deshalb NACH De-Risk.
- **Zwischenlösung** bis der App-Signing-Pfad steht: Grant/Revoke per CLI (siehe Runbook) bzw.
  ein kleines Helfer-Script; die App zeigt nur Status + „Max ABA". UX-Vertrag bleibt intakt.

### 3. Bereits umgesetzt in Session 2 (branch-unabhängig, sicher)
- **Sweep (Ebene-1-Baustein, sofort nützlich):**
  `scripts/50-sweep-earnings.sh` (Dry-Run-Default, Reserve, nie Deposits/Gas anfassend),
  `systemd/abakos-sweep.{service,timer}`, `scripts/51-install-sweep.sh` (bewusster,
  getrennter Install-Schritt — bewegt echte Mittel; Hauptadresse via `/etc/abakos/sweep.env`,
  nicht im Repo). Reserve nach Ebene-1-Sponsoring auf 0 setzen.

### Nächster Schritt
User fährt `AUTHZ-DERISK.md` (A/C/C2/D) auf der VM → JSON zurück. Dann: (a) Daemon Config vs.
Patch entscheiden, (b) Registrierungs-Flow (Operator versteckt) + (c) Desktop-Cosmos-Signing
für Grant/Revoke bauen. Sweep kann unabhängig schon jetzt installiert werden.
