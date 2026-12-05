---
name: desk-trade-lifecycle
description: Defines the exact end-to-end stages every Solana memecoin ticket must follow in PumpGrok. Enforces Lead to Audit to Context to Ticket to Human Approve to Single Buy to Monitor to Exit to Journal.
bots:
  - bot-00-chief
  - bot-01-scout
gates:
  - G-2
required_tools:
  - journal.append
required_data: []
permissions:
  max_side_effect: paper-write
  network: true
  filesystem: var
---

# Desk Trade Lifecycle

## L1 - Summary
The strict stage order every ticket follows: Lead (SCOUT), Audit (RISK), Context (WHALE plus SHILL), Ticket Creation (CHIEF), Human Approval, Single Buy (SNIPER), Monitor (RUG), Exit (EXIT), Journal (CHIEF plus EXIT). No stage may be skipped.

## L2 - Method
1. Run the stages in strict order:
   - Lead (SCOUT).
   - Audit (RISK).
   - Context (optional WHALE plus SHILL).
   - Ticket Creation (CHIEF): allocate with `pumpgrok ticket next`, write the proposal with `create`.
   - Human Approval: the operator records it. An agent may prepare the request and must not type the phrase.
     Prepare (writes nothing): `pumpgrok approval prepare --kind human_buy --ticket SOL-YYYYMMDD-NNN --mint <MINT> --size '$3.84' --slippage '3%' --sol-usd 192`
     Record (interactive terminal, operator key, exact retype): `pumpgrok approval record` with the same flags.
     The line is `APPROVE SOL-YYYYMMDD-NNN <mint> $3.84 max slippage 3%`. SOL size is `<sol> SOL`. A sell of token units is `<units> UNITS`. USD converts once at the prepared SOL/USD rate, half up. Omit `--sol-usd` and the desk reads a public SOL/USD quote; a missing quote refuses. The approval expires 300 seconds after `RISK verdict=CLEAR mint=<mint> ticket=<ticket>`.
     RISK writes that line with `pumpgrok risk verdict --ticket <ticket> --mint <mint> --verdict CLEAR`. KILL and CONDITIONAL use the same verb and never auto-place.
   - Single Buy (SNIPER): `pumpgrok sniper place --ticket <ticket> --replay <dataset>` or `--live`. Replay runs `exec.quote`, then `exec.simulate`, then `exec.place` once. Live paper uses the quote's out amount and price impact and sends no transaction.
   - Monitor (RUG), then EXIT: `pumpgrok exit monitor --ticket <ticket> --live` applies the configured exit rules. `pumpgrok exit plan --ticket <ticket> --live` names the rule and writes nothing.
   - Auto paper, opt-in only: `[paper] engagement = "paper"` and `auto_approve = true` in the operator TOML, with `[execution] mode = "paper"`. A fresh CLEAR then records one `auto/paper` approval and one buy sized by `risk.max_trade_fraction` (never above `max_token_fraction`), inside `risk.max_open_positions`. Slippage defaults to `paper.max_slippage_bps` (300). The same flag is refused when mode or engagement is not paper. Live mode still requires the human-typed phrase.
   - Journal (CHIEF plus EXIT).
2. Ticket format is `SOL-YYYYMMDD-NNN`. Generate only via:
```bash
pumpgrok ticket next
pumpgrok ticket create --mint <MINT> --ticket <LEAD-ID> --status PENDING_HUMAN
```
3. Ticket operations run through the `pumpgrok ticket` verbs; the retired root-oracle `ticket_helper.py` spellings are gone with `tools/` (05-08).

## Failure modes
- Skipped stage: the ticket returns to the skipped stage; nothing downstream counts.
- SNIPER acting on a non-APPROVED ticket: refused.
- Size or mint changed after human approval: the approval is void; re-approve.

## References
- Tools: `pumpgrok ticket` (`next`, `create`, `list`)
- Companion skills: `desk-execution-protocol` (single-send), `desk-post-trade-review` (journal)
