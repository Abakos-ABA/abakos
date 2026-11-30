# Provider-authz — De-Risking-Runbook (Schritt 1 des AUTHZ-PROVIDER-PLAN)

> **Zweck:** Vor jedem Code beweisen, dass die Chain gesponserte Bid-Deposits (Ebene 1)
> und/oder authz-exec-Bids (Ebene 2) live akzeptiert. Alle Befehle laufen **auf der
> Provider-VM** (dort liegt der Operator-Key). Der Assistant kommt NICHT an die Keyring —
> **du führst das aus**, kopierst die JSON-Ausgaben zurück, ich werte aus und baue dann
> nur den bewiesenen Zweig.
>
> Erstellt nach vollständiger Code-Verifikation (Datei:Zeile unten). Stand: siehe git.

## Was schon am Code bewiesen ist (kein Test nötig)

| Fakt | Fundstelle |
|---|---|
| Chain zieht Bid-Deposit vom **Granter**, wenn `Deposit.Sources` = `SourceGrant`; `MsgCreateBid` explizit behandelt | `chain/x/escrow/keeper/keeper.go:206-327` (Case Z.272-282, Depositor=granter Z.317) |
| Grant-Typ `DepositAuthorization`: Wert in **`SpendLimits`** (Plural), `SpendLimit` (Singular) muss 0 sein; Scope `bid` | `chain-sdk/go/node/escrow/v1/authz.go:34-165` |
| CLI baut den Grant **nativ** (kein JSON): `deposit`-Typ, Flags `--scope`, `--spend-limit` | `chain-sdk/go/cli/authz_tx.go:83-125,259` |
| CLI-Bid mit gesponsertem Deposit: Flag `--deposit-sources` (Default `grant,balance`) | `chain-sdk/go/cli/market_tx.go:44-107` + `utils.go:93-136` + `flags/deployment.go:183` |
| authz-exec vorhanden (Ebene 2): `tx authz exec <tx.json>` | `chain-sdk/go/cli/authz_tx.go:531-573` |
| Bid-Deposit-Betrag: Flag `--deposit`, sonst Market-Param `BidMinDeposit` | `chain-sdk/go/cli/utils.go:66-91` |

Offen (nur live/VM klärbar) und Ziel dieses Runbooks:
1. **Akzeptiert die Live-Chain** einen grant-gesponserten Bid end-to-end?
2. **Wird das Grant-`SpendLimit` bei Deposit-Rückgabe wieder aufgefüllt** (revolvierend =
   „max. gleichzeitig") **oder nicht** (kumulativ = „Gesamt-Budget bis Nachladen")? →
   entscheidet die Semantik des „Max ABA"-Reglers in der App.
3. Setzt **provider-services v0.14.2** die Deposit-Source per Config/Flag, oder braucht die
   Bid-Engine einen Quellcode-Patch? (Test D unten — nur inspektiv.)
4. (Ebene 2) Akzeptiert die market-ante ein `authz.MsgExec(MsgCreateBid)`?

---

## ✅ ERGEBNIS (2026-07-26) — De-Risk am Source geklärt, Patch gebaut

Die offenen Fragen 1–3 sind **aus dem Quellcode beantwortet** (deterministischer als ein
Live-Test); der VM-Zugang steht jetzt (`ssh marlon@192.168.227.128`), Baseline erfasst
(provider 240,34 ABA, tenant 245 ABA, Daemon aktiv).

| Frage | Antwort | Fundstelle |
|---|---|---|
| **#1** Chain akzeptiert grant-gesponserten Bid? | **Ja.** `SourceGrant` zieht das Deposit vom **Granter** (Hauptkonto), dekrementiert dessen SpendLimit, Depositor = Granter. `Sources` wird **in Reihenfolge** probiert. | `chain/x/escrow/keeper/keeper.go:202-344` (Grant-Case 226-326, Depositor=granter 317) |
| **#2** Regler revolvierend oder kumulativ? | **REVOLVIEREND.** Beim Bid/Lease-Close wird das SpendLimit wieder **gutgeschrieben** (`SpendLimits.Add(withdrawal)`), Kommentar: „reuse active authz without asking for renewal". → Regler = **„max. gleichzeitig fürs Hosting gebundene ABA"** (korrigiert die frühere „kumulativ"-Vermutung). | `chain/x/escrow/keeper/keeper.go:1053-1076` |
| **#3** Daemon: Config-Flag oder Patch? | **Patch** — v0.14.2 kennt **kein** `--deposit-source`-Flag (nur `--bid-deposit`) und **hardcodet** `Sources: deposit.Sources{deposit.SourceBalance}`. Das Feld existiert aber im gepinnten SDK (`pkg.akt.dev/go v0.2.16`) → **Einzeiler**. | VM: `bidengine/order.go:434-436`, `run --help`, go.mod |

**Der Patch ist geschrieben** (in den Build-Flow integriert, `scripts/10-build-provider.sh`):
`order.go` Bid-Deposit-Source `{SourceBalance}` → **`{SourceGrant, SourceBalance}`** (grant-first,
balance-fallback). **Sicherer Rollout:** ohne existierenden Grant fällt die Engine auf Balance
zurück ⇒ Verhalten **identisch zu heute**, bis das Hauptkonto einen Grant anlegt. Kein
Koordinationszwang Binary-Swap ↔ Grant.

**Was jetzt noch echt live/finanziell ist** (bewegt echten ABA-Wert → der User führt es aus):
- **Test A + C (optional, Bestätigung):** Grant vom Sponsor + gesponserter Bid end-to-end auf der
  Live-Chain. Nach dem Code-Beweis nur noch Gürtel-und-Hosenträger, **kein Gate mehr**.
- **Grant aus dem Hauptkonto** (aktiviert das Sponsoring): siehe Test A, aber `--from <hauptkonto>`
  — Haupt-Key liegt nur in der Desktop-Wallet, nicht auf der VM.

Die Tests A–E unten bleiben als exaktes Rezept für die optionale Live-Bestätigung stehen.

## Adressen & Variablen

```bash
# Auf der Provider-VM setzen:
MAIN=abakos1cy93rz4spyy4n84hmklclvc7ay9dk8kf37u725      # Hauptkonto (Sponsor/Granter)
OPERATOR=abakos13ftaxt2fahuywhdqw6aszche2epfngcsnw5u5r  # aktueller Provider-Key (Grantee)

RPC=https://rpc.abakos.ai:443
CHAIN=abakos-sandbox-1
KR=test                                                 # keyring-backend der VM (network.sh: sandbox=test)
TX="--chain-id $CHAIN --node $RPC --keyring-backend $KR --gas auto --gas-adjustment 1.4 --gas-prices 0uaba -y -o json"
Q="--node $RPC -o json"
```

> **Wichtig — Hauptkonto-Key:** Der Grant muss **von `$MAIN`** signiert werden, aber der
> Haupt-Key liegt normalerweise nur in der Desktop-Wallet, NICHT in der VM-Keyring. Für den
> De-Risk-Test brauchst du eine der beiden Optionen — **deine Entscheidung**:
> - **(sicher, empfohlen)** Zwei **Wegwerf-Keys** auf der VM (`abakosd keys add g_test`,
>   `abakosd keys add op_test`), `g_test` mit ~25 ABA aus der Wallet befüllen, und den Test
>   mit `MAIN=<g_test-addr>` / `OPERATOR=<op_test-addr>` fahren. Beweist die Mechanik ohne
>   den echten Haupt-Key anzufassen.
> - **(echt)** Haupt-Mnemonic einmalig via `abakosd keys add main --recover` in die
>   VM-Keyring importieren. Nur wenn du das auf deiner eigenen VM bewusst willst; danach
>   `abakosd keys delete main` nicht vergessen. (Ich rate zuerst zur Wegwerf-Variante.)

---

## Test A — Grant erteilen (Ebene 1)

```bash
# Hauptkonto/Sponsor erteilt dem Operator ein Bid-Deposit-Limit von 25 ABA:
abakosd tx authz grant "$OPERATOR" deposit --scope bid --spend-limit 25000000uaba \
  --from "$MAIN" $TX
```
Erwartung: `code: 0`. Danach prüfen, dass der Grant existiert:
```bash
abakosd query authz grants "$MAIN" "$OPERATOR" $Q | jq '.grants'
```
→ sollte eine `DepositAuthorization` mit `scopes:["bid"]` (bzw. `2`) und
`spend_limits: [{denom:"uaba", amount:"25000000"}]` zeigen. **JSON zurückschicken.**

## Test B — Baseline festhalten

```bash
echo "MAIN spendable:";     abakosd query bank spendable-balances "$MAIN" $Q | jq '.balances'
echo "OPERATOR spendable:"; abakosd query bank spendable-balances "$OPERATOR" $Q | jq '.balances'
```
Der Operator-Kontostand ist der springende Punkt: bei erfolgreichem Sponsoring darf sich
**nur `$MAIN`** verringern, nicht `$OPERATOR`.

## Test C — Gesponserten Bid absetzen (der eigentliche Beweis)

Damit der laufende Daemon nicht dazwischenbietet, kurz stoppen und eine offene Order
erzeugen (Test-Tenant), dann **manuell aus dem Operator-Key** bieten:

```bash
# 1) Daemon anhalten, damit nur unser manueller Bid konkurriert:
sudo systemctl stop abakos-provider

# 2) Test-Deployment als Tenant anlegen -> öffnet eine Order.
#    (nutzt den vorhandenen Test-Flow; Tenant-Key z.B. der Operator selbst oder ein Testkey)
#    Merke dir OWNER (Tenant-Adresse) und DSEQ aus der Ausgabe:
abakosd tx deployment create provider-compute/examples/hello-cpu.yaml --from "$OPERATOR" $TX
#    -> DSEQ aus Events holen:
abakosd query deployment list --owner "$OPERATOR" $Q | jq '.deployments[].deployment.id'

# 3) Auf die offene Order aus dem OPERATOR-Key bieten, Deposit gesponsert aus dem Grant:
OWNER="$OPERATOR"; DSEQ=<aus Schritt 2>
abakosd tx market bid create \
  --owner "$OWNER" --dseq "$DSEQ" --gseq 1 --oseq 1 \
  --price 1uaba \
  --deposit 5000000uaba --deposit-sources grant \
  --from "$OPERATOR" $TX
```
> Bietet der Operator auf sein eigenes Deployment, ist das nur für den De-Risk-Test ok
> (der Self-Lease-Fall stört die Mechanik-Prüfung nicht). Sauberer wäre ein separater
> Tenant-Key — falls vorhanden, den für Schritt 2 nehmen und `OWNER=<tenant>` setzen.

## Test C-Auswertung — das sind die Beweise

```bash
# a) Deposit kam aus MAIN, nicht aus OPERATOR:
abakosd query bank spendable-balances "$OPERATOR" $Q | jq '.balances'   # ~unverändert
abakosd query bank spendable-balances "$MAIN"     $Q | jq '.balances'   # -5 ABA

# b) Grant-SpendLimit ist um 5 ABA gesunken (25 -> 20 ABA):
abakosd query authz grants "$MAIN" "$OPERATOR" $Q | jq '.grants[].authorization.spend_limits'

# c) Escrow führt MAIN als Depositor des Bids:
abakosd query market bid list --provider "$OPERATOR" $Q | jq '.bids[].bid | {id,deposit}'
```
**Alle drei zurückschicken.** Wenn (a)+(b)+(c) stimmen → **Ebene-1-Mechanik live bestätigt.**

## Test C2 — revolvierend oder kumulativ? (Regler-Semantik)

```bash
# Bid wieder schließen -> Deposit sollte an den Depositor (MAIN) zurück:
abakosd tx market bid close --owner "$OWNER" --dseq "$DSEQ" --gseq 1 --oseq 1 \
  --provider "$OPERATOR" --from "$OPERATOR" $TX
sleep 8
# Ist MAIN wieder bei ~Ausgangsstand? (Deposit zurück)
abakosd query bank spendable-balances "$MAIN" $Q | jq '.balances'
# ENTSCHEIDEND: steht das Grant-SpendLimit wieder auf 25 ABA, oder bleibt es bei 20?
abakosd query authz grants "$MAIN" "$OPERATOR" $Q | jq '.grants[].authorization.spend_limits'
```
- SpendLimit zurück auf 25 → **revolvierend** → Regler = „max. gleichzeitig gebundene ABA".
- SpendLimit bleibt 20 → **kumulativ** → Regler = „Gesamt-Hosting-Budget, muss nachgeladen
  werden" (Code-Fund deutet stark auf **kumulativ** hin — hier live bestätigen).

## Test D — Daemon-Fähigkeit inspizieren (nur lesen, kein Broadcast)

Klärt, ob Ebene 1 „nur Daemon-Config" oder „Bid-Engine-Patch" ist:
```bash
# Kennt die gebaute provider-services-Binary eine Deposit-Source-Option?
provider-services run --help 2>&1 | grep -i -A1 'deposit'
# Und im gevendorten Source (Build-Verzeichnis ~/akash-provider-src):
grep -rn "DepositSource\|deposit-sources\|Sources\b\|SourceGrant\|Deposit{" \
  ~/akash-provider-src/bidengine ~/akash-provider-src/cmd 2>/dev/null | head -30
grep -n "pkg.akt.dev/go " ~/akash-provider-src/go.mod
```
→ Zeigt, ob die Bid-Engine `Deposit.Sources` überhaupt setzt und ob ein Flag/Config
existiert. **Ausgabe zurückschicken** — danach entscheide ich Config vs. Patch.

## Test E (optional, nur wenn Ebene 2 geprüft werden soll) — authz-exec-Bid

```bash
# Hauptkonto müsste dafür als Provider registriert sein UND dem Operator generisch für
# MsgCreateBid granten. Erst NACH Ebene-1-Entscheidung relevant — Details liefere ich dann.
```

---

## Aufräumen nach dem Test

```bash
# Grant wieder entziehen (Kill-Switch-Test):
abakosd tx authz revoke "$OPERATOR" /akash.escrow.v1.MsgAccountDeposit --from "$MAIN" $TX
# Test-Deployment schließen (falls noch offen):
abakosd tx deployment close --owner "$OWNER" --dseq "$DSEQ" --from "$OWNER" $TX
# Daemon wieder starten:
sudo systemctl start abakos-provider
# Wegwerf-Keys/importierten Key ggf. löschen:
# abakosd keys delete g_test op_test    # bzw. main
```
> Revoke-MsgTypeURL ist die des `MsgAccountDeposit` (weil `DepositAuthorization.MsgTypeURL()`
> genau die zurückgibt — `authz.go:43-45`). Falls der obige Pfad nicht matcht, mit
> `abakosd query authz grants-by-grantee "$OPERATOR" $Q | jq '.grants[].authorization."@type"'`
> den exakten Type-URL holen.

## Danach

Schick mir die JSON-Ausgaben von **A, C-Auswertung (a/b/c), C2 und D**. Damit steht fest:
- Ebene-1-Mechanik live: ja/nein
- Regler-Semantik: revolvierend/kumulativ
- Daemon: Config-Flag vs. Bid-Engine-Patch

und ich baue gezielt den bestätigten Zweig (Registrierungs-Flow + ggf. Daemon-Patch +
Sweep-Timer + Desktop-„Max ABA"-UI), ohne auf unbewiesenen Annahmen Code zu schreiben.
