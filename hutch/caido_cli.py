"""`hutch caido`: read what the Caido proxy recorded. Optional; nothing else in Hutch needs Caido."""

from . import ui

DEFAULT_PORT = 8080


def add_parser(sub):
    c = sub("caido", "Read what the Caido proxy recorded",
            examples=("hutch open work --caido 8080", "hutch caido history --filter 'req.host.eq:\"example.com\"'"))
    c.add_argument("--port", type=int, default=DEFAULT_PORT, metavar="PORT", help="Caido's port, 8080 by default")
    s = c.add_subparsers(dest="caido_sub", metavar="command", title="commands")
    s.add_parser("status", help="Caido's version, projects and scopes")
    s.add_parser("projects", help="list projects")
    s.add_parser("scopes", help="list scopes")
    h = s.add_parser("history", help="list recorded requests")
    h.add_argument("--filter", metavar="HTTPQL", help="only requests matching this HTTPQL filter")
    h.add_argument("--count", type=int, default=20, metavar="N", help="how many, 20 by default")
    s.add_parser("findings", help="list findings")
    q = s.add_parser("scope-check", help="is this address in scope")
    q.add_argument("url", help="address to check")
    c.set_defaults(func=run, parser=c)


async def run(args):
    if not args.caido_sub:
        args.parser.print_help()
        return
    from .caido import CaidoClient, CaidoConfig, CaidoError
    config = CaidoConfig(url=f"http://127.0.0.1:{args.port or DEFAULT_PORT}")
    try:
        async with CaidoClient(config) as caido:
            await _COMMANDS[args.caido_sub](caido, args, config)
    except CaidoError as e:
        raise ui.Fail(f"caido: {e}") from None
    except Exception as e:
        if "Cannot connect" in str(e) or "Connection refused" in str(e):
            raise ui.Fail(f"caido: nothing answers at {config.url}", "start Caido, or give its port with --port") from None
        raise


async def _status(caido, _args, config):
    info = await caido.instance_info()
    projects = await caido.list_projects()
    scopes = await caido.list_scopes()
    ui.out(f"Caido {info.get('version', '?')} on {info.get('platform', '?')}, {config.url}")
    ui.out(f"\nProjects ({len(projects)})")
    for p in projects:
        ui.out(f"  {p['name']}  {p.get('status', '?')}")
    ui.out(f"\nScopes ({len(scopes)})")
    for s in scopes:
        ui.out(f"  {s['name']}: {', '.join(s.get('allowlist', []))}")


async def _projects(caido, _args, _config):
    projects = await caido.list_projects()
    if not projects:
        ui.say("No projects.")
        return
    ui.table(("NAME", "STATUS", "SIZE"),
             [(p["name"], p.get("status", "?"), ui.size(p["size"]) if p.get("size") else "?") for p in projects])


async def _scopes(caido, _args, _config):
    scopes = await caido.list_scopes()
    if not scopes:
        ui.say("No scopes.")
        return
    for s in scopes:
        ui.out(s["name"])
        ui.out(f"  allow: {', '.join(s.get('allowlist', [])) or '(none)'}")
        if s.get("denylist"):
            ui.out(f"  deny:  {', '.join(s['denylist'])}")


async def _history(caido, args, _config):
    items = (await caido.list_requests(httpql=args.filter or None, first=args.count))["items"]
    if not items:
        ui.say("No requests.")
        return
    ui.table(("ID", "CODE", "METHOD", "HOST", "PATH"),
             [(r["id"], (r.get("response") or {}).get("statusCode", ""), r["method"], r["host"], r["path"])
              for r in items], shrink=4)


async def _findings(caido, _args, _config):
    findings = await caido.list_findings()
    if not findings:
        ui.say("No findings.")
        return
    for f in findings:
        req = f.get("request", {})
        ui.out(f"[{f['id'][:8]}] {f['title']}")
        ui.out(f"  {req.get('method', '?')} {req.get('host', '?')}{req.get('path', '?')}")
        ui.out(f"  reporter: {f.get('reporter', '?')}")


async def _scope_check(caido, args, _config):
    ui.out(f"{'in scope' if await caido.is_in_scope(args.url) else 'OUT OF SCOPE'}: {args.url}")


_COMMANDS = {"status": _status, "projects": _projects, "scopes": _scopes, "history": _history,
             "findings": _findings, "scope-check": _scope_check}
