# The applications

VXC Motors runs on eight applications, and agents reach the company only through their tools. Each application is
plain Python over a DuckDB file: no LLM decides a price, a stock level or who may approve what.

![Agents call tools over HTTP. The internal service holds seven applications and the BMW portal is a separate service](apps.svg)

```bash
python -m apps.cli                                        # who works here and how many tools each person has
python -m apps.cli tom-becker                             # Tom's tools
python -m apps.cli tom-becker crm_list_leads '{"assigned_to": "me"}'
python -m apps.server                                     # both services, :8100 and :8200
```

The first tool call builds the company's data: about 1,400 workshop jobs and 180 deals since January 2026. It is the same
every time.

## What happens to a tool call

1. **Access.** The caller's persona file lists their applications. Tom has no finance account, so `finance_kpis` is refused.
2. **Arguments.** Models write `"5"` for 5 and `null` for "not given". Harmless slips are repaired; an unknown argument
   or a value outside the list is refused with the reason.
3. **Business rules.** The tool runs in one transaction. A refusal is text the agent can act on: *"9.5% is above your
   3% limit; approval request AP-00203 sent to victor-hale"*.
4. **Audit.** Every call is written down with its caller, arguments and result, refused or not.

## Where BMW decides

Three portal tools need judgment, so an agent on BMW's side answers them, through the same proxy as everyone else:
technical cases, warranty claims and goodwill requests. The limits stay in code. The portal rejects a claim on a car
out of warranty before any agent sees it, an agent cannot approve more than 2,500 GBP, and BMW never pays more than 75%
of a goodwill repair. Without an agent, a fixed rule decides after three days.

## Try another policy

```bash
python -m sim.run --policy strict                    # one day under other limits
python -m sim.whatif --a standard --b strict         # run both and compare them
```

The policies are in [`sim/policies.yaml`](../sim/policies.yaml): add your own there. Each one can change these four limits.
`sim.run` passes them to the applications as `VXC_RULES` (JSON), so set that variable yourself only when you start
`apps.server` without `sim.run`.

| Rule | Standard |
|---|---:|
| `consultant_discount_pct` | 3 |
| `manager_discount_pct` | 8 |
| `goodwill_manager_gbp` | 500 |
| `stock_orders_per_week` | 3 |

The company's past stays the same under every policy, so two runs start from the same morning.

## Several days in a row

`POST /sim/overnight {"date": "2026-10-28"}` lets a night pass: web enquiries arrive, customers pay or ask where their car
is, BMW reports deliveries and decisions, and cars nobody checked in move to the next day with room.
`GET /sim/open-work` then lists what waits on each desk, and `GET /sim/day-report` gives the day's numbers.

## Files

| File | What |
|---|---|
| `common.py` | the tool registry, `call()` (the four steps above), the database context, the clock |
| `rules.py` | who may approve what, and the four limits |
| `crm.py` `dms.py` `workshop.py` `parts.py` `finance.py` `mail.py` `chat.py` | the internal applications |
| `bmw_portal/` | BMW's side, with its own database |
| `days.py` | the night between two days, and the open-work list |
| `server.py` | the two HTTP services and all their routes |
| `schema.py` `seed.py` `scenario_today.py` `catalog.py` | the tables, the company's history, this morning's open work, BMW's models and parts |
| `tools.py` `cli.py` `catalogue.py` | tools in-process, by hand, and the generator of [TOOLS.md](../TOOLS.md) |

Tests: `python -m unittest tests.test_systems tests.test_services`
