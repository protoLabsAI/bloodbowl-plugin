"""Two routers, two prefixes (plugin-views rule 1).

``build_view_router``  -> mounted PUBLIC at /plugins/bloodbowl      (serves the page)
``build_data_router``  -> mounted GATED  at /api/plugins/bloodbowl  (serves the board)

An iframe navigation cannot carry a bearer, so the page must be reachable without
one; everything it then reads or writes goes through the authed prefix.
"""

from __future__ import annotations

from pathlib import Path

# Module level ON PURPOSE. `from __future__ import annotations` turns every annotation
# into a string, and FastAPI resolves them with `get_type_hints` against the MODULE's
# globals — so a `Request` imported inside a router-builder is invisible to it and the
# parameter is silently demoted to a query field (422 "Field required"). Every other
# route here annotates with builtins, which is why this only bit once.
from fastapi import Request

from .pitch import MAX_PLAYERS_ON_PITCH, Player, Scenario, find_team, geometry, player_from_roster, team_names

# `store` is deliberately NOT imported here — the routers resolve it per request.
# See build_game_router for why.

WEB = Path(__file__).resolve().parent / "web"

# Only these are servable. An allowlist of suffixes rather than a traversal check
# alone: the static route is PUBLIC, so it should be incapable of serving a .py or
# a .json out of the plugin directory even if a path check is ever weakened.
_MEDIA = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    # The player icons. An image is safe to serve publicly for the same reason the
    # stylesheet is — it is decoration, and the board it decorates is already a
    # declared public view. Everything that reads or writes the BOARD stays gated.
    ".png": "image/png",
}


#: The view PAGES. They are read from disk and returned as a string, so unlike the
#: static files they carry no ETag and no Last-Modified — there is nothing for a
#: browser to revalidate against and nothing telling it not to keep the page that
#: bootstraps every module and stylesheet. Say it outright.
_PAGE_CACHE = {"Cache-Control": "no-cache"}


_STAMP: str | None = None


def asset_stamp() -> str:
    """A short token that changes whenever the view's code changes.

    Computed from the size and mtime of every module and the stylesheet, not from
    the plugin VERSION — the version moves on releases and the code moves on every
    deploy, and it is the deploys that strand a cache.

    Cheap and cached: the files cannot change under a running process, and a
    reload re-execs this module and so recomputes it.
    """
    global _STAMP
    if _STAMP is not None:
        return _STAMP
    import hashlib

    h = hashlib.sha256()
    for f in sorted([*(WEB / "js").glob("*.js"), WEB / "style.css", WEB / "index.html"]):
        try:
            st = f.stat()
        except OSError:
            continue
        h.update(f"{f.name}:{st.st_size}:{st.st_mtime_ns}".encode())
    _STAMP = h.hexdigest()[:12]
    return _STAMP


def _page(name: str) -> str:
    """A view page with its asset stamp substituted in."""
    return (WEB / name).read_text(encoding="utf-8").replace("__ASSET_STAMP__", asset_stamp())


def _cache_headers(suffix: str) -> dict:
    """How long a browser may hold one of these WITHOUT ASKING.

    ⚠️ SENDING NOTHING IS NOT "NO CACHING", IT IS THE WORST CACHING. With neither
    Cache-Control nor Expires, a browser falls back to a HEURISTIC — roughly a
    tenth of the document's age (RFC 9111 §4.2.2). These files are deployed by
    rsync, which preserves mtimes, so a plugin that had not been touched for
    three weeks was served with a three-week-old Last-Modified and cached as
    fresh for two days. The plugin was updated, the server was serving the new
    bytes, `curl` agreed — and the board in the app did not change, because the
    browser never asked.

    So the code and markup say `no-cache`, which does NOT mean "do not store": it
    means revalidate every time. With the ETag already being sent that is a 304
    and a few bytes, and it makes a plugin reload visible on the next refresh
    rather than in two days.

    The icons get a short max-age instead. There are 150-odd of them on a board,
    revalidating every one on every load is real traffic, and unlike the code
    they only change when somebody swaps the art.
    """
    if suffix in (".png", ".svg"):
        return {"Cache-Control": "public, max-age=300, must-revalidate"}
    return {"Cache-Control": "no-cache"}


def build_view_router(cfg: dict | None = None):
    from fastapi import APIRouter, HTTPException
    from fastapi.responses import FileResponse, HTMLResponse

    r = APIRouter()

    @r.get("/view", response_class=HTMLResponse)
    async def _view() -> HTMLResponse:
        return HTMLResponse(_page("index.html"), headers=_PAGE_CACHE)

    @r.get("/view3d", response_class=HTMLResponse)
    async def _view3d() -> HTMLResponse:
        """The 3D board's page — a REAL route, not a file inside the static tree.

        It was originally declared straight at the built `…/static/3d/index.html`, which
        serves fine by hand and is still the wrong shape: the host validates a view's
        declared path against the paths its ROUTERS serve (`graph/plugins/loader.py::
        _served_paths`), that set is built by exact string match, and a parameterised
        route is stored literally as `/plugins/bloodbowl/static/{path:path}` — so no
        concrete file under it can ever match. The host said so on every boot ("no
        registered router serves it — it will render a blank/404 iframe") and it was
        right about the shape even though curl got a 200.

        Rule 1 of docs/guides/building-react-plugin-views.md exists for this. Serving the
        page from a declared route is what every reference plugin does.
        """
        return HTMLResponse((WEB / "3d" / "index.html").read_text(encoding="utf-8"), headers=_PAGE_CACHE)

    @r.get("/draft", response_class=HTMLResponse)
    async def _draft_page() -> HTMLResponse:
        """The roster builder."""
        return HTMLResponse((WEB / "draft.html").read_text(encoding="utf-8"), headers=_PAGE_CACHE)

    @r.get("/models", response_class=HTMLResponse)
    async def _models_page() -> HTMLResponse:
        """The model library. A real route, like every other declared view."""
        return HTMLResponse((WEB / "models.html").read_text(encoding="utf-8"), headers=_PAGE_CACHE)

    @r.get("/static/{path:path}")
    async def _static(path: str):
        """Serve the page's own modules and stylesheet.

        Public, like the page — an iframe navigation carries no bearer, and a
        stylesheet the browser cannot fetch leaves an unreadable board. Everything
        that reads or writes the BOARD still goes through the gated prefix.
        """
        # `/v/<stamp>/…` is the same tree under a versioned name, so a deploy hands
        # every asset a URL no cache has an entry for. The stamp is not checked
        # against the current one: an old page asking for old URLs should still be
        # SERVED (it gets today's bytes), because refusing would break a tab that
        # merely has not been refreshed yet.
        if path.startswith("v/"):
            rest = path.split("/", 2)
            path = rest[2] if len(rest) > 2 else ""

        # The icons resolve through the sprite PACKS, so an operator's own
        # directory — which is deliberately outside this tree — is reachable at
        # the same URL as the shipped one. It is a separate branch rather than a
        # second root on the check below, because that check ("is it under WEB")
        # is the thing standing between a public route and the plugin's source.
        if path.startswith("sprites/"):
            from . import sprites as _sprites

            found = _sprites.locate(path[len("sprites/") :])
            if found is None or found.suffix.lower() != ".png":
                raise HTTPException(status_code=404, detail="not found")
            return FileResponse(found, media_type="image/png", headers=_cache_headers(".png"))

        target = (WEB / path).resolve()
        if not target.is_file() or WEB not in target.parents:
            raise HTTPException(status_code=404, detail="not found")
        media = _MEDIA.get(target.suffix.lower())
        if media is None:
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(target, media_type=media, headers=_cache_headers(target.suffix.lower()))

    return r


def build_data_router(cfg: dict | None = None):
    from fastapi import APIRouter, HTTPException

    r = APIRouter()

    # See build_game_router: resolved per request so a reload is not half-applied.
    def _store():
        from . import store

        return store

    def _ok(sc: Scenario) -> dict:
        _store().save(sc)
        return sc.to_dict()

    @r.get("/meta")
    async def _meta() -> dict:
        from . import sprites as _sprites

        return {
            "geometry": geometry(),
            "teams": team_names(),
            "scenario": _store().load().to_dict(),
            # Rides /meta rather than taking a route of its own: a NEW route needs a
            # process restart on a live host (FastAPI cannot swap a mounted router),
            # and the view already fetches this at boot. It is ~12kB, once.
            "sprites": _sprites.catalogue(),
            "pitch": _sprites.field_geometry(),
        }

    @r.get("/state")
    async def _state() -> dict:
        return _store().load().to_dict()

    @r.get("/roster")
    async def _roster(team: str) -> dict:
        t = find_team(team)
        if t is None:
            raise HTTPException(status_code=404, detail=f"unknown team {team!r}")
        return t

    @r.post("/teams")
    async def _teams(body: dict) -> dict:
        sc = _store().load()
        for key in ("home_team", "away_team"):
            if key in body and body[key]:
                if find_team(body[key]) is None:
                    raise HTTPException(status_code=400, detail=f"unknown team {body[key]!r}")
                setattr(sc, key, find_team(body[key])["name"])
        return _ok(sc)

    @r.post("/place")
    async def _place(body: dict) -> dict:
        sc = _store().load()
        try:
            x, y = int(body["x"]), int(body["y"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=400, detail="x and y are required integers") from None
        side = str(body.get("side") or "home")
        team = str(body.get("team") or (sc.home_team if side == "home" else sc.away_team) or "")
        position = str(body.get("position") or "")
        player, err = player_from_roster(side, x, y, team, position)
        if player is None:
            # Still allow a bare token — a blank square is a legitimate placeholder
            # while working out shapes, and refusing it would make the board unusable
            # for a team we failed to parse.
            if team or position:
                raise HTTPException(status_code=400, detail=err)
            player = Player(side=side, x=x, y=y, label=str(body.get("label") or ""))
        placed, msg = sc.place(player)
        if not placed:
            raise HTTPException(status_code=400, detail=msg)
        return _ok(sc)

    @r.post("/move")
    async def _move(body: dict) -> dict:
        sc = _store().load()
        try:
            fx, fy = int(body["from"]["x"]), int(body["from"]["y"])
            tx, ty = int(body["to"]["x"]), int(body["to"]["y"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=400, detail="from{x,y} and to{x,y} are required") from None
        p = sc.at(fx, fy)
        if p is None:
            raise HTTPException(status_code=404, detail=f"no player at ({fx},{fy})")
        sc.players.remove(p)
        p.x, p.y = tx, ty
        placed, msg = sc.place(p)
        if not placed:
            p.x, p.y = fx, fy
            sc.players.append(p)
            raise HTTPException(status_code=400, detail=msg)
        return _ok(sc)

    @r.post("/remove")
    async def _remove(body: dict) -> dict:
        sc = _store().load()
        try:
            x, y = int(body["x"]), int(body["y"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=400, detail="x and y are required integers") from None
        sc.remove_at(x, y)
        return _ok(sc)

    @r.post("/clear")
    async def _clear(body: dict | None = None) -> dict:
        sc = _store().load()
        side = (body or {}).get("side")
        sc.clear(side if side in ("home", "away") else None)
        return _ok(sc)

    @r.post("/replace")
    async def _replace(body: dict) -> dict:
        """Set the whole board at once. Backs undo: the view keeps a stack of prior
        boards and posts one back wholesale rather than replaying moves, which would
        be wrong the moment the agent edited the board in between.

        Re-hydrates any player missing a statline from the shipped roster, so a board
        restored from a hand-written or trimmed payload still gets working hover
        cards instead of a row of blanks."""
        sc = Scenario.from_dict(body or {})
        for p in sc.players:
            if not (1 <= p.x <= 15 and 1 <= p.y <= 26):
                raise HTTPException(status_code=400, detail=f"({p.x},{p.y}) is off the pitch")
            if p.position:
                # The shipped roster is the source of truth for a statline, so
                # re-hydrate unconditionally rather than only when one is missing.
                # A board placed before a roster-data fix would otherwise keep the
                # stale blanks forever — which is exactly what happened when the
                # "Skills & Traits" header bug was corrected under a live board.
                team = p.team or (sc.home_team if p.side == "home" else sc.away_team)
                full, _err = player_from_roster(p.side, p.x, p.y, team, p.position)
                if full is not None:
                    p.team, p.MA, p.ST, p.AG = full.team, full.MA, full.ST, full.AG
                    p.PA, p.AV, p.skills, p.cost, p.role = full.PA, full.AV, full.skills, full.cost, full.role
        return _ok(sc)

    @r.get("/presets")
    async def _presets() -> dict:
        from .presets import all_presets

        return {"presets": [p.to_dict() for p in all_presets()]}

    @r.post("/presets/load")
    async def _preset_load(body: dict) -> dict:
        from .presets import apply_to, find

        preset = find(str((body or {}).get("name") or ""))
        if preset is None:
            raise HTTPException(status_code=404, detail=f"no preset named {(body or {}).get('name')!r}")
        side = str((body or {}).get("side") or "")
        sc = apply_to(
            preset,
            side=side if side in ("home", "away") else "",
            mirror=bool((body or {}).get("mirror")),
            current=_store().load(),
        )
        return _ok(sc)

    @r.post("/presets/save")
    async def _preset_save(body: dict) -> dict:
        from .presets import save as save_preset

        preset, err = save_preset(
            str((body or {}).get("name") or ""), _store().load(), note=str((body or {}).get("note") or "")
        )
        if preset is None:
            raise HTTPException(status_code=400, detail=err)
        return {"ok": True, "saved": preset.name}

    @r.post("/presets/delete")
    async def _preset_delete(body: dict) -> dict:
        from .presets import delete

        done, err = delete(str((body or {}).get("name") or ""))
        if not done:
            raise HTTPException(status_code=400, detail=err)
        return {"ok": True}

    @r.get("/previous")
    async def _previous() -> dict:
        """The board as it was before the last write — the restart-proof safety net
        behind the view's in-session undo."""
        prev = _store().load_previous()
        return {"scenario": prev.to_dict() if prev else None}

    return r


def build_game_router(cfg: dict | None = None, announce=None):
    """The match, over HTTP.

    Every route here goes through ``engine.game``, which is the same code the
    agent's tools call. The view and the coach therefore cannot end up playing by
    different rules — the alternative is two implementations of a turnover that
    agree right up until they don't.
    """
    from fastapi import APIRouter, HTTPException

    r = APIRouter()

    # Imported per REQUEST, not per router-build, and that is not fussiness.
    # The host cannot swap a mounted router, so a router that binds `act` at
    # build time keeps calling the ORIGINAL function object for the life of the
    # process — while a lazy import elsewhere (store.py resolves `Match` inside a
    # function) picks the reloaded one up. The plugin then runs NEW state with OLD
    # rules, which is worse than not reloading at all: the symptoms are a match
    # payload carrying fields the engine does not honour. Looking the module up on
    # each call costs a dict lookup and makes `POST /enabled` mean what it says.
    def engine():
        from .engine import game

        return game

    def _owed():
        from .engine import handover

        m = _store().load_match()
        return handover.owed(m) if m is not None else {}

    def _handover(before: dict):
        """Publish who the match is now waiting on. Called after every route that
        can change whose move it is — which is the human's three.

        `announce` is passed IN rather than imported: a router that reached back
        into its own package to find the bus would be a circular import in daylight,
        and one that looked itself up in `sys.modules` would work until somebody
        loaded the plugin under a different name (which `harness.py` does).
        """
        if announce is not None:
            announce(before, _owed())

    def _store():
        from . import store

        return store

    def _need_match():
        m = _store().load_match()
        if m is None:
            raise HTTPException(status_code=404, detail="no match in progress")
        return m

    # --- drafting a team --------------------------------------------------------
    # A saved roster is a DRAFT LIST — who is on the team — not a board. Placing it is a
    # separate step, so the same squad can be set up in as many shapes as a coach wants.

    @r.get("/draft/options/{team}")
    async def _draft_options(team: str) -> dict:
        from . import draft as _d

        opts = _d.team_options(team)
        if opts is None:
            raise HTTPException(status_code=404, detail=f"unknown team {team!r}")
        return {"ok": True, **opts}

    @r.get("/draft")
    async def _draft_list() -> dict:
        from . import draft as _d
        from .pitch import rosters

        return {
            "ok": True,
            "rosters": _d.saved(),
            "teams": [{"name": t["name"], "tier": t.get("tier")} for t in rosters().get("teams", [])],
        }

    @r.post("/draft/import/fumbbl")
    async def _draft_import_fumbbl(body: dict | None = None) -> dict:
        """A FUMBBL team JSON in, a draft list out — with what did not map NAMED.

        The JSON is POSTED rather than fetched. This plugin declares `network: []`
        and says so in its README; spending that on a convenience a coach can
        supply from `fumbbl.com/api/team/get/<id>` in their own browser would be a
        bad trade, and the naming work — which is the whole difficulty — is the
        same either way.

        `save` is opt-in and defaults OFF, so an import can be inspected before it
        becomes a stored roster. It saves even when illegal, like every other
        draft route: an imported league team legitimately breaks drafting limits
        it was never subject to.
        """
        from . import draft as _d
        from . import fumbbl as _f

        body = body or {}
        team_json = body.get("team")
        if not isinstance(team_json, dict):
            raise HTTPException(status_code=400, detail="expected {'team': <the FUMBBL team JSON>}")

        report = _f.import_team(team_json, name=str(body.get("name") or ""))
        if report["ok"] and body.get("save"):
            report["roster"] = _d.save(report["roster"]["name"], report["roster"])
            report["saved"] = True
        return report

    @r.get("/draft/{name}")
    async def _draft_get(name: str) -> dict:
        from . import draft as _d

        d = _d.load(name)
        if d is None:
            raise HTTPException(status_code=404, detail=f"no roster named {name!r}")
        return {"ok": True, "roster": d, "price": _d.price(d), "problems": _d.problems(d)}

    @r.put("/draft/{name}")
    async def _draft_save(name: str, body: dict | None = None) -> dict:
        """Save a draft list, LEGAL OR NOT, and report what is wrong with it.

        Refusing an illegal roster would make the builder unusable: a team is over budget
        and short of players for most of the time it is being built. The problems ride
        with it instead, so nothing is lost and nothing is pretended.
        """
        from . import draft as _d

        try:
            saved_roster = _d.save(name, body or {})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "roster": saved_roster,
            "price": _d.price(saved_roster),
            "problems": _d.problems(saved_roster),
        }

    @r.delete("/draft/{name}")
    async def _draft_delete(name: str) -> dict:
        from . import draft as _d

        return {"ok": _d.delete(name)}

    @r.post("/draft/{name}/place")
    async def _draft_place(name: str, side: str = "home", preset: str = "") -> dict:
        """Put a saved squad on the practice board — the scenario-testing path.

        Refuses an ILLEGAL roster here, unlike saving: a half-drafted team on the board is
        a scenario nobody meant to test, and the board is shared state.
        """
        from . import draft as _d
        from .pitch import player_from_roster

        roster = _d.load(name)
        if roster is None:
            raise HTTPException(status_code=404, detail=f"no roster named {name!r}")
        bad = _d.problems(roster)
        if bad:
            raise HTTPException(status_code=400, detail="; ".join(bad))

        side = "away" if side == "away" else "home"
        sc = _store().load()
        sc.players = [p for p in sc.players if p.side != side]
        setattr(sc, f"{side}_team", roster.get("team") or "")

        if preset:
            # Into a NAMED SHAPE. The shipped presets are legal setups by construction
            # (tests/test_presets.py checks every one against the board's own review), so
            # placing exactly their squares inherits that rather than re-deriving it.
            from .presets import apply_to, find

            shape = find(preset)
            if shape is None:
                raise HTTPException(status_code=404, detail=f"no preset named {preset!r}")
            # `apply_to` owns the mirroring, so a home shape can be dropped into the away
            # half without this route re-implementing the geometry.
            #
            # MIRROR FIRST, THEN TAKE THE TARGET SIDE. `side=` filters on the preset's OWN
            # stored side, and every shipped shape stores home rows — so asking it for
            # "away" matched nothing, the shape came back empty, and the top-up quietly
            # fielded eleven players with NOBODY on the Line of Scrimmage. Legal-looking
            # right up until the board reviewed it.
            laid = apply_to(shape, side="", mirror=(side == "away"), current=sc)
            squares = [{"x": p.x, "y": p.y, "label": p.label or ""} for p in laid.players if p.side == side]
            drafted = []
            for position in _d.squad(roster)[:MAX_PLAYERS_ON_PITCH]:
                player, why = player_from_roster(side, 1, 1, roster.get("team") or "", position)
                if player is None:
                    return {"ok": False, "error": why}
                drafted.append({"player": player, "MA": player.MA, "ST": player.ST, "AV": player.AV})
            # A shape is not always eleven — top it up so a full side takes the field.
            if len(squares) < len(drafted):
                taken = [(int(q["x"]), int(q["y"])) for q in squares]
                squares += [
                    {"x": x, "y": y, "label": "fill"}
                    for x, y in _d.fill_squares(side, taken, len(drafted) - len(squares))
                ]
            for row, square in _d.assign(drafted, squares):
                player = row["player"]
                player.x, player.y = int(square["x"]), int(square["y"])
                sc.players.append(player)
            _store().save(sc)
            # Report the board's own verdict rather than claiming legality.
            verdict = sc.review(side)
            return {
                "ok": True,
                "placed": len(sc.players) - len([p for p in sc.players if p.side != side]),
                "side": side,
                "team": roster.get("team"),
                "preset": shape.name,
                # Against the whole draft list, not the fielded eleven — a 14-player squad
                # in an 11-square side has 3 in reserve, which is the number a coach wants.
                "benched": max(0, len(_d.squad(roster)) - MAX_PLAYERS_ON_PITCH),
                # The board's own verdict, not a claim of legality made here.
                "setup": verdict,
                "refused": [],
            }

        # Rows behind the Line of Scrimmage, filled outward from the centre — a legal-ish
        # starting shape rather than a formation. `bb_pitch_setup` and the presets are
        # where a coach picks the actual set-up; this just gets the squad onto the pitch.
        rows = [13, 12, 11] if side == "home" else [14, 15, 16]
        order = [8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15]
        placed, refused = 0, []
        # ELEVEN, not sixteen. A Team Draft List may hold up to 16, but "11 players on the
        # pitch — the limit is 11" is the board's own rule; the rest are the reserves box.
        for i, position in enumerate(_d.squad(roster)[:MAX_PLAYERS_ON_PITCH]):
            player, why = player_from_roster(
                side, order[i % len(order)], rows[i // len(order)], roster.get("team") or "", position
            )
            if player is None:
                refused.append(why)
                continue
            sc.players.append(player)
            placed += 1
        _store().save(sc)
        return {"ok": True, "placed": placed, "side": side, "team": roster.get("team"), "refused": refused}

    # --- the model library ------------------------------------------------------
    # GATED, like every other data route. Uploads are a coach's own files; the meshes are
    # served back through here rather than the public static tree so nothing a person
    # drops in becomes unauthenticated content on the box.

    @r.get("/models")
    async def _models_catalogue() -> dict:
        from . import models as _m

        return {"ok": True, "teams": _m.catalogue(), "max_bytes": _m.MAX_BYTES, "suffixes": sorted(_m.ALLOWED_SUFFIXES)}

    @r.post("/models/{team}/{position}")
    async def _model_upload(team: str, position: str, request: Request, filename: str = "") -> dict:
        """Upload a mesh as a RAW BODY, with the name in `?filename=`.

        Not multipart, deliberately: `UploadFile` needs `python-multipart`, FastAPI raises
        for it at ROUTER-BUILD time rather than on the request, and this plugin ships with
        no runtime pip dependencies at all. One missing wheel would take down every route
        on this router — the board included — to add a form parser we do not need for a
        single file. `fetch(url, {method:"POST", body: file})` sends the bytes directly.
        """
        from . import models as _m

        names = _m.resolve(team, position)
        if names is None:
            raise HTTPException(status_code=404, detail=f"no positional {position!r} on {team!r}")
        try:
            return {"ok": True, "model": _m.save_model(*names, filename, await request.body())}
        except ValueError as exc:
            # A rejected upload is an ordinary answer with a reason, not a 500 — the
            # person is standing at a file picker and needs to know what to pick instead.
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @r.delete("/models/{team}/{position}")
    async def _model_delete(team: str, position: str) -> dict:
        from . import models as _m

        names = _m.resolve(team, position)
        if names is None:
            raise HTTPException(status_code=404, detail="unknown positional")
        return {"ok": _m.delete_model(*names)}

    @r.get("/models/{team}/{position}/file")
    async def _model_file(team: str, position: str):
        from fastapi.responses import FileResponse as _FR

        from . import models as _m

        names = _m.resolve(team, position)
        found = _m.find_model(*names) if names else None
        if found is None:
            raise HTTPException(status_code=404, detail="no model for that positional")
        return _FR(found, media_type="model/gltf-binary" if found.suffix == ".glb" else "model/gltf+json")

    @r.get("/game")
    async def _game() -> dict:
        m = _store().load_match()
        if m is None:
            return {"ok": False, "match": None}
        return {"ok": True, **engine().state_report(m)}

    @r.post("/game/new")
    async def _new(body: dict | None = None) -> dict:
        body = body or {}
        sc = _store().load()
        if not sc.players:
            raise HTTPException(status_code=400, detail="the board is empty — set a scenario up first")
        # HEAD-TO-HEAD: `you` names the side the person at the board plays, and the
        # agent takes the other. Left out, nobody owns anything and the board stays
        # permissive — one person moving both teams, which is the practice board and
        # is still the default.
        # `you="neither"` is FULL AI: both seats are agent-played and the game runs
        # itself to full time. Started from the board there is no conversation
        # behind it, so the seats get their own pair rather than sharing the
        # Activity thread — see Match.session_ids.
        yours = body.get("you")
        controllers: dict = {}
        session_ids = None
        if str(yours or "").strip().lower() == "neither":
            controllers = {"home": "agent", "away": "agent"}
            from . import _ai_sessions

            session_ids = _ai_sessions("")
        elif yours in ("home", "away"):
            controllers = {yours: "human", ("away" if yours == "home" else "home"): "agent"}
        m = engine().new_match(
            sc,
            seed=int(body.get("seed") or 0),
            kicking_to=("away" if body.get("kicking_to") == "away" else "home"),
            controllers=controllers,
            session_ids=session_ids,
        )
        _store().save_match(m)
        # The kick-off may already be waiting on the agent — for a question, or
        # because they received. Tell them before anybody has to wonder why nothing
        # is happening.
        from .engine import pace

        pace.reset()
        _handover({})
        return {"ok": True, "match": m.to_dict(include_log=False)}

    @r.get("/game/legal")
    async def _legal(player: str) -> dict:
        return engine().legal_moves(_need_match(), player)

    @r.post("/game/act")
    async def _act(body: dict) -> dict:
        m = _need_match()
        body = body or {}
        # Forward the WHOLE command rather than naming the fields. Listing them
        # meant a Block's `target` was silently dropped the moment Blocking was
        # added — the request answered 200 with ok:false and the board simply did
        # nothing, which reads as a dead button rather than a bug.
        cmd = {k: v for k, v in body.items() if k != "action"}
        cmd["player"] = str(cmd.get("player") or "")
        before = len(m.events)
        was = _owed()
        report = engine().act(m, str(body.get("action") or "move"), cmd, by="human")
        _store().save_match(m)
        _handover(was)
        report["match"] = m.to_dict(include_log=False)
        report["log"] = [e.text for e in m.events[before:] if e.text]
        return report

    @r.post("/game/choose")
    async def _choose(body: dict | None = None) -> dict:
        """Answer the question a Kick-off Event stopped to ask. The board is where
        a coach will see it asked, so the board is where they must be able to
        answer — the pitch view refuses every other click until they do."""
        m = _need_match()
        before = len(m.events)
        was = _owed()
        out = engine().resolve_choice(m, dict(body or {}), engine().dice_for(m), by="human")
        if out.get("ok"):
            _store().save_match(m)
        _handover(was)
        out["log"] = [e.text for e in m.events[before:] if e.text]
        out["match"] = m.to_dict(include_log=False)
        return out

    @r.post("/game/nudge")
    async def _nudge() -> dict:
        """Tell the agent it is their move — again.

        The handover is normally automatic and this should never be needed. It is
        here because a nudge CAN be lost: the agent restarts mid-turn, the job is
        cancelled, a bus hiccup. When that happens the board is correct, it is
        genuinely the agent's move, and nothing is going to happen — which looks
        exactly like the agent thinking. Without this the only way out is a new
        match, which throws the game away to fix a lost message.

        Unconditional on purpose: `announce` normally suppresses a repeat of the
        same handover, and a repeat is precisely what is being asked for.
        """
        m = _need_match()
        from .engine import handover

        owed = handover.owed(m)
        if not owed:
            return {"ok": False, "error": "nobody is waiting on a move"}
        if announce is not None:
            announce({}, owed)
        from . import runner

        runner.nudge()
        return {"ok": True, "nudged": owed}

    @r.post("/game/end-turn")
    async def _end_turn() -> dict:
        m = _need_match()
        was = _owed()
        out = engine().end_turn(m, by="human")
        _store().save_match(m)
        _handover(was)
        out["match"] = m.to_dict(include_log=False)
        return out

    @r.post("/game/kickoff")
    async def _kickoff(body: dict | None = None) -> dict:
        m = _need_match()
        want = str((body or {}).get("receiving") or "")
        side = want if want in ("home", "away") else m.opponent(m.clock.active)
        before = len(m.events)
        engine().start_drive(m, receiving=side)
        _store().save_match(m)
        return {
            "ok": True,
            "drive": m.drive,
            "receiving": side,
            "log": [e.text for e in m.events[before:] if e.text],
            "match": m.to_dict(include_log=False),
        }

    @r.post("/game/abandon")
    async def _abandon() -> dict:
        return {"ok": True, "discarded": _store().clear_match()}

    @r.get("/game/log")
    async def _log(last: int = 40) -> dict:
        from .engine.events import describe

        m = _need_match()
        n = max(1, min(int(last), 200))
        return {
            "ok": True,
            "log": [
                {
                    "kind": e.kind,
                    "actor": e.actor,
                    "text": describe(e),
                    # `rolls` stays the coach's own sentence, unchanged. `dice` is the
                    # same rolls structured, so the view can PAINT a face without
                    # parsing English back out of a line written to be read.
                    # Both, not one: the sentence is what the agent quotes and what a
                    # copy-paste of the log has to survive, and re-deriving it in JS
                    # would be a second describe() to drift from this one.
                    "rolls": [x.describe() for x in e.rolls],
                    "dice": [x.to_dict() for x in e.rolls],
                }
                for e in m.events[-n:]
            ],
        }

    return r
