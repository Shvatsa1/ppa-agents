"""Entry point.

    python -m ppa serve
    python -m ppa deal create --name N [--valuation-date YYYY-MM-DD] [--fye MM-DD] [--target T --acquirer A]
    python -m ppa upload --deal ID FILE... [--role ROLE]
    python -m ppa run --deal ID [--agents a,b]
    python -m ppa questions --deal ID [--all]
    python -m ppa answer --deal ID QUESTION_ID VALUE
    python -m ppa model --deal ID
    python -m ppa market status
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path


def _fye(text: str) -> str:
    from ppa.orchestrator.step import parse_fye
    try:
        return parse_fye(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _print_agents(state, names: list[str], deal_id: str) -> None:
    from ppa.state import store
    cells = ((state.output_report or {}).get("model") or {}).get("cells_by_agent") or {}
    events = store.run_log(deal_id)
    for name in names:
        board = state.agents.get(name)
        status = board.status if board else "not_run"
        questions = sum(1 for q in state.questions if q.agent == name)
        start = end = None
        for event in events:
            if event.agent != name:
                continue
            if event.kind == "agent_start":
                start = event.ts
            elif event.kind in ("agent_end", "agent_blocked", "agent_error"):
                end = event.ts
        seconds = "-"
        if start and end:
            try:
                seconds = f"{(datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds():.1f}s"
            except ValueError:
                seconds = "-"
        print(f"{name}  {status}  {seconds}  questions {questions}  cells {cells.get(name, 0)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ppa")
    sub = parser.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="start the web UI")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true")

    deal = sub.add_parser("deal", help="deal commands")
    deal_sub = deal.add_subparsers(dest="deal_cmd", required=True)
    create = deal_sub.add_parser("create")
    create.add_argument("--name", required=True)
    create.add_argument("--target", default="")
    create.add_argument("--acquirer", default="")
    create.add_argument("--valuation-date", default=None)
    create.add_argument("--fye", default=None, type=_fye)
    create.add_argument("--currency", default="INR")
    create.add_argument("--unit", default="INR_mn")

    upload = sub.add_parser("upload")
    upload.add_argument("--deal", required=True)
    upload.add_argument("files", nargs="+")
    upload.add_argument("--role", default=None)

    run = sub.add_parser("run")
    run.add_argument("--deal", required=True)
    run.add_argument("--agents", default=None, help="comma-separated agent names; default is every built agent")

    questions = sub.add_parser("questions")
    questions.add_argument("--deal", required=True)
    questions.add_argument("--all", action="store_true")

    answer = sub.add_parser("answer")
    answer.add_argument("--deal", required=True)
    answer.add_argument("question_id")
    answer.add_argument("value")

    model = sub.add_parser("model")
    model.add_argument("--deal", required=True)

    _register_market(sub)

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn
        print(f"PPA Workbench on http://{args.host}:{args.port}  (Ctrl+C to stop)")
        uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload)
        return 0

    if args.cmd == "deal":
        from ppa.state import store
        from ppa.state.models import DealMeta
        meta = DealMeta(id=store.new_deal_id(args.name), name=args.name, target=args.target,
                        acquirer=args.acquirer, valuation_date=args.valuation_date,
                        fiscal_year_end=args.fye, currency=args.currency, base_unit=args.unit)
        store.create_deal(meta)
        print(meta.id)
        return 0

    if args.cmd == "upload":
        from ppa.intake.uploads import add_local_file
        for raw in args.files:
            rec = add_local_file(args.deal, Path(raw), role=args.role)
            print(f"{rec.role}  {rec.name}")
        return 0

    if args.cmd == "run":
        from ppa.agents.registry import active_agents
        from ppa.orchestrator import flow, runner
        names = [n.strip() for n in args.agents.split(",")] if args.agents else None
        if not names:
            state = runner.run_all(args.deal)
            shown = [a.name for a in active_agents()]
        elif len(names) == 1:
            state = runner.run_agent(args.deal, names[0])
            shown = names
        else:
            state = flow.run(args.deal, set(names), active_agents())
            shown = names
        _print_agents(state, shown, args.deal)
        return 0

    if args.cmd == "questions":
        from ppa.orchestrator.step import ensure_fiscal_year_end
        from ppa.state import store
        with store.edit(args.deal) as state:
            ensure_fiscal_year_end(state)
        rows = [q for q in state.questions if args.all or not q.answer]
        rows.sort(key=lambda q: (not q.blocking, q.id))
        for q in rows:
            mark = "blocking" if q.blocking and not q.answer else (q.answer or "open")
            print(f"{q.id}  {mark}  {q.text}")
        return 0

    if args.cmd == "answer":
        from ppa.orchestrator import runner
        try:
            runner.answer_question(args.deal, args.question_id, args.value)
        except KeyError:
            print(f"unknown question {args.question_id}")
            return 1
        except ValueError as exc:
            print(exc)
            return 1
        print(args.question_id)
        return 0

    if args.cmd == "model":
        from ppa.agents.base import RunContext
        from ppa.excel.model import write_model
        from ppa.orchestrator.flow import new_run_ts
        from ppa.state import store
        state = store.load(args.deal)
        run_ts = new_run_ts()
        run_dir = store.deal_dir(args.deal) / run_ts
        run_dir.mkdir(parents=True, exist_ok=True)
        ctx = RunContext(deal_id=args.deal, run_ts=run_ts, run_dir=run_dir,
                         upload_dir=store.upload_dir(args.deal))
        report = write_model(state, ctx)
        state.output_report = {**(state.output_report or {}), "model": report}
        store.save(state)
        print(report["path"])
        for agent, n in sorted((report.get("cells_by_agent") or {}).items()):
            print(f"{agent}  {n}")
        print(f"pending {report.get('pending_count', 0)}")
        return 0

    if args.cmd == "market":
        return _run_market(args)

    return 1


def _register_market(sub) -> None:
    """Spec 02 registers the real commands. Until that module exists, a stub keeps the name."""
    try:
        from ppa.market.cli import register
    except ImportError:
        market = sub.add_parser("market")
        market_sub = market.add_subparsers(dest="market_cmd", required=True)
        for name in ("build-pack", "fetch-rates", "fetch-reference", "update", "status"):
            market_sub.add_parser(name)
        return
    register(sub)


def _run_market(args) -> int:
    try:
        from ppa.market.cli import run
    except ImportError:
        print(f"market {args.market_cmd} is not built yet (spec 02)")
        if args.market_cmd == "status":
            from ppa.market.pack import PackMissing, coverage
            try:
                print(coverage())
            except PackMissing as exc:
                print(exc)
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
