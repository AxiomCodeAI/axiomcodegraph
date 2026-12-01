"""graph_sql.py — everything the graph is asked, answered in SQL over .axiomcode/out/graph.sqlite.

One module, because there is one question set: what must change with a declaration, what reads or uses it, what it
reaches, which tests reach it, and the chain of calls between two things. The hooks import it; `axiomcode impact`
and `axiomcode path` are being moved onto it.

WHY IT EXISTS. The same answers used to come from Soufflé over 45 relations exported to .facts — 401 MB on a
1.23M-LOC Java bundle. Profiled there with the export already cached, writing the per-query facts was 4.2 s and
Soufflé 18.8 s, and at --depth 1 a query still cost 21 s of 26 s: the transitive closure is a few seconds, and the
rest is carrying the graph across a process boundary and reading it back, once per query. Querying the bundle in
place removes both. Measured over 40 random methods of that bundle: a median 6.94 s, p90 23.8 s and max 30.5 s
became a flat 1.5-2.0 s, and the 19 of 40 that exceeded the edit hook's timeout=14 became none.

CORRECTNESS. Checked against impact.dl as SETS, not counts, on randomly sampled targets: 30 targets over two
bundles (12 on 298k LOC, 18 on 1.23M LOC), 0 disagreements, across the contract, resolved and by-name tiers.
validate/fastimpact_parity.py is that harness and exits non-zero on any set-level disagreement. Comparing sets is
what caught both bugs a counts check would have passed — see the notes on recursion and on display ambiguity below.

WHAT IT DECLINES. A constructor: impact.dl counts who instantiates the type, which is not a call edge, so
answering from call_edges alone under-reported (4 callers as 2). impact() returns None there and the caller falls
back, which is right for that kind.
"""
import bisect, os, re, sqlite3, json, collections, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import ax_edges
import ax_registration

NEEDED = ('symbols', 'call_edges', 'overrides', 'call_sites', 'unresolved_sites')
# 12, NOT 6, AND THE CAP SAVED NOTHING. This is the depth the hooks' own CLI fallback asks for (`--depth 12`), so a
# lower one here made the same hook line mean two different things depending on which engine served it — and the
# shim serves it first. Measured on the JVM parser: `QueryParser.parsePseudoSelector` at depth 6 reaches 10 callables and 0
# TESTS; at 12 it reaches 893 and 811. "0 test(s) reach the change" for a method 811 tests reach is the most
# misleading line this plugin can put in an agent's context. The cost of the cap, on the same target: 1.58 s at 6
# against 1.56 s at 12 — it bought nothing. (Depth 40, the CLI's own default, is 1.90 s and reaches 1,929 / 1,498;
# the hooks bound it at 12 deliberately, and now both sides bound it there.)
DEPTH = 12


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def certain(repo):
    """True when this graph carries every relation the answer needs; False means the caller should use impact.dl."""
    db = os.path.join(os.environ.get('AXIOMCODE_GRAPH') or os.path.join(repo, '.axiomcode'), 'out', 'graph.sqlite')
    if not os.path.exists(db): return False
    try:
        con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
        try: return NEEDED <= tuple(sorted(_tables(con) & set(NEEDED))) or set(NEEDED) <= _tables(con)
        finally: con.close()
    except sqlite3.Error:
        return False


def impact(repo, target, depth=DEPTH, file=None):
    """{contract, reads, byname, reached, tests, overloads} for one declaration, or None when it is not in the graph.
    `file`: the file the declaration is in, when the caller knows it (an edit does)"""
    db = os.path.join(os.environ.get('AXIOMCODE_GRAPH') or os.path.join(repo, '.axiomcode'), 'out', 'graph.sqlite')
    if not os.path.exists(db): return None
    con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    try:
        if not set(NEEDED) <= _tables(con): return None
        q = con.execute
        # `Owner.m(p)` — A RETYPED PARAMETER, and the shape `changed` emits for exactly that edit (#1033). The
        # lookup below is an EXACT match on `display`, which no parenthesised target can ever equal, so the most
        # consequential signature edit there is declined here and fell through to the Datalog path — into the
        # hook's 14 s budget, which on a large graph it does not make. The hook then prints "(impact unavailable)".
        # Resolved to the declaring method, and the parameter is checked to exist rather than assumed: a name that
        # is not a parameter of that method is a DIFFERENT question (a one-argument signature), and the rules
        # answer it with their own ~20 cases, so it still declines.
        param = None
        # `file:line` — THE DECLARATION AT THAT LINE, the target `changed` hands a hook for every edited declaration.
        # By name (`main`, `run`) the lookup below matched every declaration carrying it, and the hook's blast radius
        # for an edit in one `plan` named the callers of another. The callable whose header is on the line; else the
        # narrowest one spanning it; nothing on the line declines, as an unknown name does.
        def at_line(t):
            m_ = re.fullmatch(r'(.+?):(\d+)', t)
            if not m_: return None
            f_, l_ = m_.group(1), int(m_.group(2))
            r_ = q("SELECT id, kind, method_id FROM symbols WHERE file=? AND line=? AND method_id IS NOT NULL "
                   "ORDER BY COALESCE(end_line, line) - line LIMIT 1", (f_, l_)).fetchall()      # a function on line 1, not its module
            if not r_:
                r_ = q("SELECT id, kind, method_id FROM symbols WHERE file=? AND line<=? AND COALESCE(end_line, line)>=? AND method_id IS NOT NULL "
                       "ORDER BY COALESCE(end_line, line) - line LIMIT 1", (f_, l_, l_)).fetchall()
            return r_[:1]
        m_par = re.fullmatch(r'(.+?)\(\s*([A-Za-z_]\w*)\s*\)', target.strip())
        if m_par:
            base, pname = m_par.group(1).strip(), m_par.group(2)
            brows = at_line(base)
            if brows is None: brows = q("SELECT id, kind, method_id FROM symbols WHERE display=? AND method_id IS NOT NULL", (base,)).fetchall()
            if not brows: return None
            if not _has(lambda sql, *p_: q(sql, p_).fetchall(), 'refs'): return None
            ok = False
            for i_, _k, _m in brows:
                srow = q("SELECT file, line, end_line FROM symbols WHERE id=?", (i_,)).fetchone()
                if not srow or not srow[0]: continue
                if q("""SELECT 1 FROM refs WHERE file=? AND line BETWEEN ? AND ? AND name=?
                          AND entity_kind IN ('PARAMETER','PARAM','LAMBDA_PARAMETER') LIMIT 1""",
                     (srow[0], srow[1], srow[2] or srow[1], pname)).fetchone(): ok = True; break
            if not ok: return None
            target, param, rows = base, pname, brows
        elif at_line(target.strip()) is not None:
            rows = at_line(target.strip())
        else:
            rows = q("SELECT id, kind, method_id FROM symbols WHERE display=? AND method_id IS NOT NULL", (target,)).fetchall()
            if not rows: rows = q("SELECT id, kind, method_id FROM symbols WHERE display=?", (target,)).fetchall()
            # A FILE and a BARE NAME are the two other shapes an edit produces, and an exact match on
            # `display` is neither, so both declined here and fell through to the rules — into the hook's
            # 14 s budget, which on a large graph it does not make (#1033). A file is the callables
            # declared in it; a bare name is the declarations carrying it. Both seed the same walk the
            # qualified shape does and both still meet every guard below, so a file whose callables are
            # all fields or constructors declines exactly as one of them would on its own.
            if not rows and '(' not in target and ('/' in target or re.search(r'\.[A-Za-z]\w*$', target)):
                rows = q("SELECT id, kind, method_id FROM symbols WHERE file=? AND method_id IS NOT NULL", (target,)).fetchall()
            if not rows and '.' not in target and '/' not in target:
                rows = q("SELECT id, kind, method_id FROM symbols WHERE name=? AND method_id IS NOT NULL", (target,)).fetchall()
        # ONE DECLARATION, NOT EVERY ONE OF ITS NAME. A display is not unique: two modules both called `utils` each
        # with a `helper`, two packages each with a `Config.load`. An edit knows its file, and without it the removal of
        # one `helper` was answered with the callers and tests of the other as well
        if file and len(rows) > 1:
            ph_ = ','.join('?' * len(rows))
            keep = {r_[0] for r_ in q(f"SELECT id FROM symbols WHERE id IN ({ph_}) AND file = ?", (*[r_[0] for r_ in rows], file))}
            if keep: rows = [r_ for r_ in rows if r_[0] in keep]
        if not rows: return None
        # A FIELD is declined for the same reason a constructor is, and the failure it caused was worse. What
        # depends on a field is a READ or a WRITE — rows in `refs` and `field_access`, not in `call_edges` — so
        # walking call_edges for a field id finds nothing and this returned a dict of zeros rather than None. The
        # hook prints a dict of zeros as "reaches 0 more callable(s) ...; 0 test(s) reach the change", which is not
        # "I cannot answer this", it is a confident claim that the edit is contained, on the plugin's most-used
        # line. Measured on a Java bundle: `Lexer.isEmitPending` and `TreeBuilder.baseUri` are fields, and both
        # answered 0/0 where the rules answer 1838/1468 and 1896/1522.
        if all(not m for _, _, m in rows): return None
        # A CONSTRUCTOR is declined, not guessed. impact.dl counts who instantiates the type — edges that are not
        # call_edges — so answering one from call_edges alone under-reports silently (4 callers reported as 2, and
        # the by-name tier empty). Returning None sends the caller to impact.dl, which is right for this kind.
        if any((k or '') == 'constructor' for _, k, _ in rows): return None
        # AND DECLINED FOR THE SAME REASON WHEN THE GRAPH HAS A FRAMEWORK HOP. `fw_edge` and `uses_fixture` enter the
        # closure in impact.dl and are absent here, so on a graph carrying them this answers a SMALLER set — and this
        # entry point is what the HOOKS call first, which means an under-reported blast radius in an agent's context
        # on every edit. `_has_framework_hops` runs the rules' own join (ax_registration.key_edges, caps included),
        # so it declines only where there is something to miss; the caller falls back to axiomcode-impact.
        try:
            # INDEXED BY FILE. This ran as one flat list scanned in full on every lookup, and the lookup is
            # not rare: key_edges calls it once per registration site — 23,834 times on a 366-file graph, where
            # it cost 7.0 s of a 7.6 s query, 93% of the whole call. It is paid BEFORE this path can decide
            # whether it even covers the target, so the cost lands on every query whatever is asked, does not
            # move with --depth or --limit, and does not fall on a second run: the flat floor of #1033. The
            # scan is quadratic in graph size (more spans per lookup AND more lookups), which is why it reads
            # as a cliff rather than a gradient. A span can only contain a line in its own file, so grouping by
            # file makes each lookup scan one file's methods instead of the project's.
            spans = {}
            for i_, f_, a_, b_ in q("SELECT id, file, line, end_line FROM symbols WHERE method_id IS NOT NULL AND file IS NOT NULL AND line > 0"):
                spans.setdefault(f_, []).append((a_, b_ or a_, i_))
            def _at(f_, l_):
                best = None
                for a_, b_, i_ in spans.get(f_, ()):
                    if a_ <= l_ <= b_ and (best is None or (b_ - a_) < best[0]): best = (b_ - a_, i_)
                return best[1] if best else None
            if _has_framework_hops(lambda sql, *p_: q(sql, p_).fetchall(), _at): return None
        except Exception:
            return None
        ids = [i for i, _, _ in rows]
        ph = ','.join('?' * len(ids))
        # what must change with it: the overrides of this method and what it overrides, itself never listed
        contract = sorted({r[0] for r in q(
            f"""SELECT DISTINCT s.display FROM overrides o JOIN symbols s ON s.id=o.overriding_method_id
                WHERE o.method_id IN ({ph}) AND s.id NOT IN ({ph})""", ids + ids)} |
            {r[0] for r in q(
            f"""SELECT DISTINCT s.display FROM overrides o JOIN symbols s ON s.id=o.method_id
                WHERE o.overriding_method_id IN ({ph}) AND s.id NOT IN ({ph})""", ids + ids)} |
            # …and the dispatch base with no override row, which the rules report as "it implements this" (#1011)
            ({r[0] for r in q(
            f"""SELECT DISTINCT s.display FROM dispatch_candidates dc JOIN symbols s ON s.method_id = dc.base_method_id
                WHERE dc.candidate_method_id IN ({ph}) AND dc.base_method_id <> dc.candidate_method_id AND s.id NOT IN ({ph})
                  AND dc.basis <> 'structural'
                  AND NOT EXISTS (SELECT 1 FROM overrides o WHERE (o.method_id = dc.base_method_id AND o.overriding_method_id = dc.candidate_method_id)
                                                               OR (o.overriding_method_id = dc.base_method_id AND o.method_id = dc.candidate_method_id))""",
            ids + ids)} if 'dispatch_candidates' in _tables(con) else set()) |
            # …and, asked of the base, the implementations it dispatches to ("implements it")
            ({r[0] for r in q(
            f"""SELECT DISTINCT s.display FROM dispatch_candidates dc JOIN symbols s ON s.method_id = dc.candidate_method_id
                WHERE dc.base_method_id IN ({ph}) AND dc.base_method_id <> dc.candidate_method_id AND s.id NOT IN ({ph})
                  AND dc.basis NOT IN ('structural', 'value')
                  AND NOT EXISTS (SELECT 1 FROM overrides o WHERE (o.method_id = dc.base_method_id AND o.overriding_method_id = dc.candidate_method_id)
                                                               OR (o.overriding_method_id = dc.base_method_id AND o.method_id = dc.candidate_method_id))""",
            ids + ids)} if 'dispatch_candidates' in _tables(con) else set()))
        # reads / uses it, resolved: an edge the engine typed
        # NO self-exclusion here: a method that calls itself, or one overload that calls another, IS a caller and
        # impact.dl lists it (LDAPOperationManager.modifyAttributes does exactly this, as a known_edge). Excluding
        # the target's own ids dropped it and was a real disagreement the parity harness caught.
        # the TIER comes back with the caller. Discarding it here is how this path reported a hand-off
        # (`callback_registered`) and a capped fan-out (`fan_capped`) as `resolved` — the strongest claim
        # the tool makes — while the rules, which read the same column, now do not (#1131). A caller with
        # several sites is named once, under the best of them.
        # A call inside a mock's stub or verification is `stubs it`, and is not walked below: the same set the rules
        # and the path export read (ax_edges.stub_sites).
        stubs = ax_edges.stub_sites(lambda s_, p_: q(s_, p_).fetchall())
        con.execute("CREATE TEMP TABLE _stub(id TEXT PRIMARY KEY)")
        con.executemany("INSERT OR IGNORE INTO _stub VALUES(?)", [(x,) for x in stubs])
        # …and so is an unresolved call on a package's value (ax_edges.library_receiver_sites): it has no edge to walk,
        # and it is no by-name reader of a project method, so the by-name count below leaves it out too
        con.executemany("INSERT OR IGNORE INTO _stub VALUES(?)", [(x,) for x in ax_edges.library_receiver_sites(lambda s_, p_: q(s_, p_).fetchall())])
        # A CALLER IS ITS ID, NOT ITS DISPLAY. Every unnamed function of a file carries one display (`<arrow>`,
        # `<lambda>`), and so does every module body of one basename (`app.<module>`): keyed by display, the arrow in a
        # test and the arrow in the source that really calls this were one row, located at whichever came first in the
        # table ("called by <arrow> event-bus.js:52" for a caller in a test file)
        _reads = collections.defaultdict(set); _disp = {}; _sites = collections.defaultdict(list)
        for c, d, tier, sid in q(f"""SELECT DISTINCT s.id, s.display, ce.tier, ce.call_site_id FROM call_edges ce JOIN symbols s ON s.id=ce.caller_id
                             WHERE ce.callee_method_id IN ({ph})""", ids):
            cert = ax_edges.direct_cert(ax_edges.STUB_TIER if sid in stubs else tier)
            _reads[c].add(cert); _disp[c] = d
            if sid: _sites[c].append((cert, sid))
        # …and the end a FRAMEWORK hands it over from (#1509): a task's .delay() producer, a signal's sender, a route
        # table, a Depends() default. The rules list it as a `framework` dependent, so this does too, or the hook
        # line and `impact` name different dependents for the same declaration. A direct row only, as in the rules:
        # it does not enter the walk below.
        if 'ext_framework_edge' in _tables(con):
            for c, d in q(f"""SELECT DISTINCT s.id, s.display FROM ext_framework_edge f JOIN symbols s ON s.id=f.c0
                                WHERE f.c1 IN ({ph}) AND f.c0 <> f.c1""", ids):
                _reads[c].add('framework'); _disp[c] = d
        read_cert = {c: ax_edges.best_cert(cs) for c, cs in _reads.items()}                 # by caller id
        # where each caller is located: its call sites of its surest certainty, as the rules pick (lowest of those)
        sites = {c: [s_ for ct, s_ in v if ct == read_cert[c]] for c, v in _sites.items()}
        read_ids = sorted(_reads, key=lambda c: (_disp[c] or '', c))
        reads = [_disp[c] for c in read_ids]
        # reads / uses it, by name: a site naming this method whose receiver the engine could not type. The parser
        # records callee_name and the bundle indexes it, so this is a lookup and not an inference.
        short = target.rsplit('.', 1)[-1]
        if at_line(target.strip()):                                  # file:line: the name its declaration carries
            short = (q("SELECT name FROM symbols WHERE id=?", (ids[0],)).fetchone() or [short])[0]
        _bn = {}
        for c, d, sid in q("""SELECT DISTINCT s.id, s.display, cs.id FROM call_sites cs JOIN unresolved_sites us ON us.call_site_id=cs.id
               JOIN symbols s ON s.id=cs.caller_id WHERE cs.callee_name=? AND cs.id NOT IN (SELECT id FROM _stub)""", (short,)):
            if c in _reads: continue
            _bn[c] = d; sites.setdefault(c, []).append(sid)
        byname_ids = sorted(_bn, key=lambda c: (_bn[c] or '', c)); byname = [_bn[c] for c in byname_ids]
        # the two counts. Each edge table joins in its OWN recursive branch so SQLite drives them by index; building
        # one combined edge CTE first scans all 608k edges per call (1.89 s against 0.02 s for the same answer).
        # THE DISPATCH HOP IS NARROWED, the same way the RULES narrow it. `edge.facts` is written by
        # axiomcode-path, which keeps a base -> candidate pair only when the candidate is client code, is not
        # the base itself, and its owner type is instantiated somewhere in the repo. impact.dl reads that file
        # (`.input edge`) and never sees the rest. Walking the RAW table here therefore reached declarations
        # the rules do not, which is the over-claiming direction and the one that cannot be explained away as
        # a missing layer. Measured against impact.dl on a Java bundle, over-claimed declarations per target:
        # 34, 81, 59, 10 before, and 0 after, on all four.
        # Built once into a temp table rather than joined inline: the recursive branch runs per hop, and the
        # `type_instantiated` subquery inside it is the shape the comment above this block warns about. The
        # build is one scan (0.011 s median of five, 9,014 pairs down to 6,614) and the index keeps the hop indexed.
        dispatch = 'dispatch_candidates' in _tables(con)
        if dispatch and 'methods' in _tables(con):
            # `value` pairs (#1206) are exempt: a function stored in a holder runs whether or not its owner is constructed
            inst = ("AND (dc.basis = 'value' OR m.owner_type_id IS NULL OR m.owner_type_id IN (SELECT type_id FROM type_instantiated)"
                    " OR NOT EXISTS (SELECT 1 FROM type_instantiated))") if 'type_instantiated' in _tables(con) else ""
            con.execute(f"""CREATE TEMP TABLE _disp AS
                SELECT DISTINCT dc.base_method_id b, dc.candidate_method_id c
                FROM dispatch_candidates dc JOIN methods m ON m.id=dc.candidate_method_id
                WHERE m.provenance='client' AND dc.base_method_id<>dc.candidate_method_id {inst}""")
            # a call through a holder the engine could name (#1206): walk fn -> the caller, not fn -> a shared base
            if 'ext_fn_value_call' in _tables(con):
                con.execute("INSERT INTO _disp SELECT DISTINCT c0, c1 FROM ext_fn_value_call")
            con.execute("CREATE INDEX _disp_c ON _disp(c)")
        elif dispatch:
            # no `methods` table: the narrowing cannot be applied, so fall back to the raw pairs rather than
            # dropping the hop altogether. Under-reporting the closure is the worse failure of the two.
            con.execute("""CREATE TEMP TABLE _disp AS
                SELECT DISTINCT base_method_id b, candidate_method_id c FROM dispatch_candidates""")
            con.execute("CREATE INDEX _disp_c ON _disp(c)")
        rec = ("SELECT value, 0 FROM json_each(?)\n"
               "  UNION SELECT ce.caller_id, r.d+1 FROM call_edges ce JOIN r ON ce.callee_method_id=r.id WHERE r.d<?"
               " AND ce.call_site_id NOT IN (SELECT id FROM _stub)")
        args = [json.dumps(ids), depth]
        if dispatch:
            rec += "\n  UNION SELECT d.b, r.d+1 FROM _disp d JOIN r ON d.c=r.id WHERE r.d<?"
            args.append(depth)
        # ONE walk of the closure; the count, the test count and the few test names the summary line shows are
        # all read off the same rows. Running it twice (once to count, once to name) doubled the cost of the call.
        rows = q(f"""WITH RECURSIVE r(id,d) AS ({rec})
                     SELECT DISTINCT r.id, s.is_test, s.display FROM r LEFT JOIN symbols s ON s.id=r.id""", args).fetchall()
        seen_ids = {x[0] for x in rows}
        # AN OVERRIDE IS ALREADY COUNTED, under `contract`. `Element.removeAttr` calls `super.removeAttr`, so it is
        # a caller in call_edges and it lands in the closure — while the rules put it under "must change with it"
        # and keep it OUT of `reached`. Counting it in both roles made this path report 14 reached where the rules
        # report 12, which is the over-claiming direction and the one that cannot be explained away as a missing
        # layer. The walk still goes THROUGH them: the tests that reach the change via an override stay.
        contract_ids = {r[0] for r in q(f"SELECT DISTINCT overriding_method_id FROM overrides WHERE method_id IN ({ph})", ids)} \
                     | {r[0] for r in q(f"SELECT DISTINCT method_id FROM overrides WHERE overriding_method_id IN ({ph})", ids)}
        # …and the DISPATCH BASE the engine records no override row for (#1011). A bodiless interface method is a
        # waypoint the walk passes through, not a callable the change breaks, and in a structurally typed language
        # there is no override row to put it under the contract the way Java's is. Same treatment either way:
        # traversed, so its callers are still found, and reported as a contract rather than as reached.
        if dispatch:
            contract_ids |= {r[0] for r in q(f"""SELECT DISTINCT dc.base_method_id FROM dispatch_candidates dc
                WHERE dc.candidate_method_id IN ({ph}) AND dc.base_method_id <> dc.candidate_method_id
                  AND dc.basis <> 'structural'
                  AND NOT EXISTS (SELECT 1 FROM overrides o WHERE (o.method_id = dc.base_method_id AND o.overriding_method_id = dc.candidate_method_id)
                                                               OR (o.overriding_method_id = dc.base_method_id AND o.method_id = dc.candidate_method_id))""", ids)}
        seen_ids -= contract_ids
        n = len(seen_ids)
        tset = {x[0] for x in rows if x[1] == 1} - contract_ids
        t = len(tset)
        test_names = [x[2] for x in rows if x[1] == 1 and x[2] and x[0] not in contract_ids][:3]
        if param:
            # the rules put the declaring method in `direct` as "declares it" — it is the declaration the edit
            # is inside, so omitting it under-reports by the one row the caller is certain to care about
            own = {r[0]: r[1] for r in q(f"SELECT id, display FROM symbols WHERE id IN ({ph})", ids) if r[1]}
            _disp.update(own)
            read_ids = sorted(set(read_ids) | set(own), key=lambda c: (_disp[c] or '', c)); reads = [_disp[c] for c in read_ids]
            byname_ids = [c for c in byname_ids if c not in own]; byname = [_bn[c] for c in byname_ids]
        return dict(target=target, overloads=len(ids), contract=contract, reads=reads, read_ids=read_ids, read_cert=read_cert,
                    byname=byname, byname_ids=byname_ids, sites=sites,
                    reached=max(0, n - len(ids)), tests=t, test_names=test_names, test_ids=sorted(tset), depth=depth)
    finally:
        con.close()


def _at(q, ids):
    """display -> 'file:line', so a printed row can be opened."""
    out = {}
    for d, f, ln in q(f"SELECT display, file, line FROM symbols WHERE id IN ({','.join('?'*len(ids))})", ids):
        if d not in out and f: out[d] = f"{f}:{ln or 0}"
    return out


# THE ROWS A HOOK LISTS, WHICHEVER PATH ANSWERED. The hooks take `direct` from impact_shaped below when it answers and
# from `axiomcode-impact --json` when it declines. The rules also put `alongside` rows in `direct` (a sibling of the
# same type, a type declared in the same file): no call, no reference, only that a fix touching one often touches the
# other. impact_shaped never makes them, so the same edit listed them among "reads / uses it" when the rules answered
# and not when the fast path did: on a Java method with no caller, 1 row against 3. They are not uses, and a hook's
# line is read as "what breaks", so neither path lists them there. `axiomcode impact` still prints them under their
# own heading, and --json still carries them in `direct`.
HOOK_HIDDEN = frozenset({'alongside'})


def hook_direct(j):
    """the `direct` rows of an impact answer (either path's dict) that a hook lists: all but the HOOK_HIDDEN tiers, and
    but a name match on a package's value (ax_edges.LIBRARY_BYNAME_WHY), which the fast path does not count either."""
    return [x for x in (j or {}).get('direct', []) if x.get('certainty') not in HOOK_HIDDEN and x.get('why') != ax_edges.LIBRARY_BYNAME_WHY]


def impact_shaped(repo, target, depth=DEPTH, tests_shown=3, file=None):
    """the same dict shape `hooks/changes.py` already formats from `axiomcode impact --json`, so the hook's
    presentation is untouched by the swap. `reached` and `tests` are lists because the formatter takes len() of
    them; only the first few tests carry names, which is all it prints."""
    r = impact(repo, target, depth, file=file)
    if r is None: return None
    db = os.path.join(os.environ.get('AXIOMCODE_GRAPH') or os.path.join(repo, '.axiomcode'), 'out', 'graph.sqlite')
    con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    try:
        q = con.execute
        # only the rows that get PRINTED need a location: the formatter shows 4 per line. Resolving file:line for
        # every display cost 5.7 s against 1.7 s on a target with 739 callers, to fill in text nobody sees.
        SHOWN = 8
        at = {}
        # a contract row is a display (an override has a name of its own); a caller is located by its id, since an
        # unnamed function or a module body shares its display with every other one (impact above)
        for d, f, ln in (q(f"SELECT display, file, line FROM symbols WHERE display IN ({','.join('?' * len(r['contract'][:SHOWN]))})",
                           r['contract'][:SHOWN]) if r['contract'] else ()):
            if d not in at and f: at[d] = f"{f}:{ln or 0}"
        # …at its LOWEST CALL SITE, the line the rules print (axiomcode-impact: the first site, of the surest certainty),
        # in the caller's own file (a site is written in its caller; Java stores the site's path absolute); a row with
        # no site (a framework hand-off) at its declaration
        ids_ = r['read_ids'][:SHOWN] + r['byname_ids'][:SHOWN]
        decl = {i: (f, ln) for i, f, ln in (q(f"SELECT id, file, line FROM symbols WHERE id IN ({','.join('?' * len(ids_))})", ids_) if ids_ else ()) if f}
        by_site = {s_: i for i in ids_ for s_ in r['sites'].get(i, ())}
        low = {}
        for j in range(0, len(by_site), 400):
            chunk = list(by_site)[j:j + 400]
            for sid, ln in q(f"SELECT id, start_line FROM call_sites WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                if ln and int(ln) > 0: low[by_site[sid]] = min(int(ln), low.get(by_site[sid], int(ln)))
        at_id = {i: f"{f}:{low.get(i) or ln or 0}" for i, (f, ln) in decl.items()}
        def mk(d, i, role, cert):
            why = ('calls a method of this name (receiver not typed)' if cert == 'by name'
                   else ax_edges.DIRECT_WHY.get(cert, 'calls it'))
            return dict(display=d, role=role, certainty=cert, at=at_id.get(i, ''), why=why)
        rc = r.get('read_cert') or {}
        direct = [mk(d, i, 'uses', rc.get(i, 'resolved')) for d, i in zip(r['reads'], r['read_ids'])] + \
                 [mk(d, i, 'uses', 'by name') for d, i in zip(r['byname'], r['byname_ids'])]
        tests = [dict(display=d, owner=d.rsplit('.', 1)[0] if '.' in d else d, name=d.rsplit('.', 1)[-1])
                 for d in r.get('test_names', [])[:tests_shown]]
        tests += [dict(display='', owner='', name='')] * max(0, r['tests'] - len(tests))
        return dict(contract=[dict(display=d, why='overrides it', at=at.get(d, '')) for d in r['contract']],
                    direct=direct, reached=[None] * r['reached'], tests=tests, unresolved_inside=0, _sql=True,
                    test_ids=r.get('test_ids', []))   # the hooks build a runnable test command from these
    finally:
        con.close()


# ── path: the chain of calls from A to B ──────────────────────────────────────────────────────────────────
TRAVERSE = ('known_edge', 'multi_inferred', 'ambient_terminal', 'intrinsic_terminal')


def _ids(q, name):
    r = [x[0] for x in q("SELECT id FROM symbols WHERE display=? AND method_id IS NOT NULL", (name,))]
    return r or [x[0] for x in q("SELECT id FROM symbols WHERE display=?", (name,))]


def path(repo, src, dst, max_hops=8, tiers=TRAVERSE):
    """the shortest chain src -> dst as [(display, tier_into_it)], or None. BFS from src, one indexed frontier a hop."""
    db = os.path.join(os.environ.get('AXIOMCODE_GRAPH') or os.path.join(repo, '.axiomcode'), 'out', 'graph.sqlite')
    if not os.path.exists(db): return None
    con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    try:
        q = con.execute
        s, d = _ids(q, src), set(_ids(q, dst))
        if not s or not d: return None
        # src and dst may be the same declaration (or two overloads of it): the chain is that node, zero hops. The
        # BFS below only tests membership after taking an edge, so this case has to be answered before it starts.
        both = [i for i in s if i in d]
        if both:
            nm = q("SELECT display FROM symbols WHERE id=?", (both[0],)).fetchone()
            return [(nm[0] if nm else both[0], None)]
        seen = {i: None for i in s}; frontier = list(s); ph = ','.join('?' * len(tiers))
        for _ in range(max_hops):
            if not frontier: break
            fp = ','.join('?' * len(frontier))
            rows = q(f"""SELECT ce.caller_id, ce.callee_method_id, ce.tier FROM call_edges ce
                         WHERE ce.caller_id IN ({fp}) AND ce.callee_method_id IS NOT NULL
                           AND ce.tier IN ({ph})""", frontier + list(tiers)).fetchall()
            nxt = []
            for a, b, tier in rows:
                if b in seen: continue
                seen[b] = (a, tier); nxt.append(b)
                if b in d:
                    chain = []; cur = b
                    while cur is not None:
                        prev = seen[cur]
                        chain.append((cur, prev[1] if prev else None))
                        cur = prev[0] if prev else None
                    chain.reverse()
                    names = dict(q(f"SELECT id, display FROM symbols WHERE id IN ({','.join('?'*len(chain))})",
                                   [c[0] for c in chain]).fetchall())
                    return [(names.get(i, i), t) for i, t in chain]
            frontier = nxt
        return None
    finally:
        con.close()


# ── the transitive layer, for `impact`'s own output ──────────────────────────────────────────────────────
LOCAL_KINDS = {'LOCAL_VARIABLE', 'PARAMETER', 'LAMBDA_PARAMETER', 'VARIABLE', 'PARAM'}

MAX_HOP = 40          # `up(q, a, d+1) :- up(q, b, d), edge(a, b, _), d < 40` — the same bound the rules carry


def _closure(cur, seeds, byname=()):
    """up/reach: everything that can reach a seed through resolved calls, at its SHORTEST hop count.

    `up(q,m,0) :- seed(q,m)` · `up(q,c,1) :- seed_byname(q,c)` · `up(q,a,d+1) :- up(q,b,d), edge(a,b,_), d<40`
    Walked a level at a time rather than as one recursive CTE: `reach` is the MINIMUM depth a node is found at, and
    a CTE that UNIONs on (id, depth) keeps every depth instead, then needs a second pass to take the min.
    """
    depth = {m: 0 for m in seeds}
    frontier = list(depth)
    d = 0
    while frontier and d < MAX_HOP:
        nxt = []
        for i in range(0, len(frontier), 400):                    # SQLite caps variables per statement
            chunk = frontier[i:i + 400]
            ph = ','.join('?' * len(chunk))
            for (a,) in cur.execute(f"SELECT DISTINCT a FROM edge WHERE b IN ({ph})", chunk):
                if a not in depth: depth[a] = d + 1; nxt.append(a)
        if d == 0:                                                 # seed_byname enters at depth 1, beside the first hop
            for c in byname:
                if c not in depth: depth[c] = 1; nxt.append(c)
        frontier = nxt; d += 1
    return depth


def solve(rows, targets, depth_cap=MAX_HOP):
    """rows: the input relations the exporter already built, {name: [tuple, …]}. targets: the query ids.
    Returns the same dict Impact.solve() returns, so the formatter cannot tell which engine produced it."""
    con = sqlite3.connect(':memory:'); cur = con.cursor()
    cur.executescript(DDL)
    ins = lambda t, n, rs: cur.executemany(f"INSERT INTO {t} VALUES ({','.join('?' * n)})", rs)
    ins('edge', 3, rows.get('edge', []))
    ins('test_method', 1, [(m,) for m in rows.get('test_method', [])])
    ins('fixture', 1, [(m,) for m in rows.get('fixture', [])])
    ins('owner', 2, rows.get('owner', []))
    ins('member', 4, rows.get('member', []))
    ins('decl_file', 2, rows.get('decl_file', []))
    ins('kindt', 2, rows.get('kind', []))
    con.commit()
    out = {k: [] for k in ('contract', 'direct', 'direct_edge', 'seed', 'seed_byname', 'reach', 'reach_sure',
                           'parent_up', 'test_near', 'test_hit', 'test_stub', 'inherited_test', 'extbind', 'gen_fired',
                           'caller_handles', 'caller_unhandled', 'target_throws')}
    for q in targets:
        seeds = [m for (qq, m) in rows.get('seed', []) if qq == q]
        byname = [c for (qq, c) in rows.get('seed_byname', []) if qq == q]
        sure = [m for (qq, m) in rows.get('seed_sure', []) if qq == q]
        depth = _closure(cur, seeds, byname)
        out['seed'] += [[m, q] for m in seeds]
        out['seed_byname'] += [[c, q] for c in byname]
        out['reach'] += [[m, str(d), q] for m, d in depth.items()]
        out['reach_sure'] += [[m, q] for m in _closure(cur, sure)]
        # parent_up(q,a,b,t) :- reach(q,a,d), d>0, reach(q,b,d-1), edge(a,b,t)
        for i in range(0, len(depth), 400):
            chunk = list(depth)[i:i + 400]
            ph = ','.join('?' * len(chunk))
            for a, b, t in cur.execute(f"SELECT a, b, t FROM edge WHERE a IN ({ph})", chunk):
                da, db = depth.get(a), depth.get(b)
                if da and db is not None and da == db + 1: out['parent_up'].append([a, b, t, q])
        out['test_hit'] += _tests(cur, depth, q)
        near = {}
        for m, d, via, _q in out['test_hit']:
            if m not in near or int(d) < int(near[m]): near[m] = d
        out['test_near'] = [[m, d, q] for m, d in near.items()]
    con.close()
    # Soufflé writes each relation in its btree order, and the formatter's tie-breaks (the files line, the entry
    # points) inherit whatever order the rows arrive in. Sorting to the same canonical order is what makes the two
    # engines byte-identical rather than merely set-equal — it was the only difference on the first hub target tried.
    for name, per_q in out.items():
        for q, rows in per_q.items():
            per_q[q] = sorted(rows, key=lambda r: tuple(int(x) if isinstance(x, str) and x.lstrip('-').isdigit() else x for x in r))
    return out


def _tests(cur, depth, q):
    """test_hit: a test whose own body reaches the change, or one a fixture runs before it, or one declared beside
    a reached non-test in the same test file. The `via` column is what carried it ("" when the test itself)."""
    if not depth: return []
    hits = []
    ids = list(depth)
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]; ph = ','.join('?' * len(chunk))
        for (m,) in cur.execute(f"SELECT m FROM test_method WHERE m IN ({ph})", chunk):
            hits.append([m, str(depth[m]), '', q])
        # a fixture the framework runs before the tests of the type that owns it
        for fx, t in cur.execute(f"""SELECT f.m, o.t FROM fixture f JOIN owner o ON o.c=f.m
                                      WHERE f.m IN ({ph})""", chunk):
            for (m,) in cur.execute("""SELECT mem.s FROM member mem JOIN test_method tm ON tm.m=mem.s
                                        WHERE mem.t=?""", (t,)):
                hits.append([m, str(depth[fx]), fx, q])
        # a reached class / module in a test file: the tests declared in that same file run with it
        for c, f in cur.execute(f"""SELECT d.s, d.f FROM decl_file d JOIN kindt k ON k.s=d.s
                                     WHERE d.s IN ({ph}) AND k.k IN ('class','module')
                                       AND d.s NOT IN (SELECT m FROM test_method)""", chunk):
            for (m,) in cur.execute("""SELECT d2.s FROM decl_file d2 JOIN test_method tm ON tm.m=d2.s
                                        WHERE d2.f=?""", (f,)):
                hits.append([m, str(depth[c]), c, q])
    return hits


# ── solve: the relations `axiomcode impact` prints, built from the bundle, no .facts and no Soufflé ───────────
# `edge` is what the closure walks, and it is four things, exactly as the path tool exports them: a resolved
# client call (its tier), a call into a library (terminal — nothing is inferred past it), `defines` (a callable
# declared inside another, by line span), and `dispatch` (a candidate the engine narrowed a virtual call to).

def overload_impl_edges(q):
    """[(call_site_id, caller_id, implementation_id, tier)]: a call that selected an OVERLOAD SIGNATURE runs the
    implementation of that overload set. The compiler binds `pick(1)` to `function pick(x: number): number`, a declaration
    with no body, and call_edges records exactly that — so the implementation, the one body that runs, had no caller at
    all: an edit to it reached no test, `impact` called it local and `path` called the test and it independent. The
    engine's own answer is ext_call_runs_edge (caller -> the implementation a call runs); this pairs it with the call
    site that selected a same-named signature declared above the implementation (same file, same owner). A placeholder
    name (`<arrow>`) names no overload set: two arrows of one file share it, and the engine's identity rows would pair
    them."""
    if not q("SELECT 1 FROM sqlite_master WHERE name='ext_call_runs_edge'"): return []
    return [tuple(r) for r in q("""SELECT DISTINCT e.call_site_id, e.caller_id, r.c1, e.tier
                                   FROM ext_call_runs_edge r
                                   JOIN call_edges e ON e.caller_id = r.c0
                                   JOIN methods s ON s.id = e.callee_method_id
                                   JOIN methods i ON i.id = r.c1
                                   WHERE r.c1 <> e.callee_method_id AND s.name = i.name AND s.file_path = i.file_path
                                     AND COALESCE(s.owner_type_id, '') = COALESCE(i.owner_type_id, '')
                                     AND s.name NOT LIKE '<%' AND s.end_line < i.start_line
                                     AND s.provenance = 'client' AND i.provenance = 'client'
                                     AND NOT EXISTS (SELECT 1 FROM call_edges x WHERE x.call_site_id = e.call_site_id
                                                     AND x.callee_method_id = r.c1)""")]


def _edges(q):
    # a call inside a mock's stub or verification is not an edge: the same set the path export drops (ax_edges.stub_sites)
    stubs = ax_edges.stub_sites(lambda s, p: q(s, *p))
    e = [(r[1], r[2], r[3]) for r in q("""SELECT call_site_id, caller_id, callee_method_id, tier FROM call_edges
                                          WHERE callee_method_id IS NOT NULL AND callee_provenance='client'""") if r[0] not in stubs]
    e += [(c, i, t) for s, c, i, t in overload_impl_edges(q) if s not in stubs]
    e += [(r[0], r[1], 'library') for r in q("""SELECT DISTINCT caller_id, callee_method_id FROM call_edges
                                                WHERE tier='boundary_lib' AND callee_method_id IS NOT NULL""")]
    # defines: the innermost enclosing callable, from the line spans of the callables in each file
    # ONE row per id, the last, exactly as the path tool's `{r['id']: dict(r) for r in …}` keeps it. The id is a
    # hash of the display, so an anonymous class collides across files: `Database.Vendor.<anon TriFunction>.apply`
    # is one id with rows in six files. Taking every row put that id into six span buckets and nested it under
    # unrelated methods in each — 13 defines edges that do not exist, and 56 phantom nodes in the closure.
    # The path tool builds `{r['id']: dict(r) for r in SELECT * WHERE method_id IS NOT NULL OR type_id IS NOT NULL}`
    # and filters AFTER — so an id whose last row is a TYPE row is dropped there. Filtering first and deduping
    # second keeps it, which is not the same set. The id is a hash of the display, so an anonymous class collides
    # across files (`Database.Vendor.<anon TriFunction>.apply` has rows in six), which is why this matters at all.
    one = {}
    for i, f, ln, en, mid, kind, disp, qn in q("""SELECT id, file, line, end_line, method_id, kind, display, qualified_name
                                        FROM symbols WHERE method_id IS NOT NULL OR type_id IS NOT NULL"""):
        one[i] = (f, ln, en, mid, kind, disp, qn)
    # the same builder the path tool exports with (ax_edges.defines_edges): generated members and equal spans (#1402, #1399, #1598)
    e += ax_edges.defines_edges(((f, ln, en, i, disp, mid, qn) for i, (f, ln, en, mid, kind, disp, qn) in one.items()
                                if mid and kind != 'module'), ax_edges.sites_of(lambda s, p: q(s, *p)))
    have = {(a, b) for a, b, _ in e}
    # the same narrowing the path tool applies: a candidate whose owner type is never instantiated anywhere is not a
    # dispatch the program can take. Without it the closure gains edges Soufflé never had (25 extra nodes on a
    # sampled target), because every same-named override of an uninstantiated type becomes reachable.
    disp = {(r[0], r[1]) for r in q("""SELECT DISTINCT dc.base_method_id, dc.candidate_method_id
                                       FROM dispatch_candidates dc JOIN methods m ON m.id=dc.candidate_method_id
                                       WHERE m.provenance='client' AND dc.base_method_id<>dc.candidate_method_id
                                         AND (dc.basis = 'value' OR m.owner_type_id IS NULL
                                              OR m.owner_type_id IN (SELECT type_id FROM type_instantiated)
                                              OR NOT EXISTS (SELECT 1 FROM type_instantiated))""")}
    if q("SELECT 1 FROM sqlite_master WHERE name='ext_fn_value_call'"):                 # g.q returns the rows (a list)
        disp |= {(r[0], r[1]) for r in q("SELECT DISTINCT c0, c1 FROM ext_fn_value_call")}      # the route through a named holder (#1206)
    e = [(a, b, 'dispatch' if (a, b) in disp else t) for a, b, t in e] + [(a, b, 'dispatch') for a, b in disp if (a, b) not in have]
    return e


def _rev(edges):
    r = {}
    for a, b, t in edges: r.setdefault(b, []).append((a, t))
    return r


def reach_from(rev, seeds, byname=(), cap=40, gate=None):
    """up/reach: everything that can reach a seed, at its SHORTEST hop count.
    `up(q,m,0) :- seed(q,m)` · `up(q,c,1) :- seed_byname(q,c)` · `up(q,a,d+1) :- up(q,b,d), edge(a,b,_), d<cap`
    Walked a level at a time: `reach` is the MINIMUM depth, and a recursive CTE unioning on (id, depth) keeps every
    depth a node is reached at instead, which then needs a second pass to take the min.
    `gate` (state_gate() below) is dl/impact.dl's `upg`: an edge that reaches its callee only through what one
    instance was given is walked as (node, T, callee) through T's own code, and leaves it only for a caller whose
    receiver may be an allocation given that callee, or whose receiver's allocation is unknown."""
    if not gate: gate = {'gate': {}, 'world': {}, 'alloc': {}, 'calloc': {}, 'copen': set()}
    G, world, galloc, calloc, copen = gate['gate'], gate['world'], gate['alloc'], gate['calloc'], gate['copen']

    def leaves(c, a, t, f):
        if (c, a) in copen: return True
        return (c, a) not in calloc or bool(calloc[(c, a)] & galloc.get((t, f), set()))

    depth = {m: 0 for m in seeds}; seen = {(m, None) for m in seeds}
    frontier = list(seen); d = 0
    while frontier and d < cap:
        nxt = []
        def push(a, g):
            if (a, g) in seen: return
            seen.add((a, g)); nxt.append((a, g))
            if a not in depth: depth[a] = d + 1
        for b, g in frontier:
            for a, _t in rev.get(b, ()):
                if g is None:
                    ts = G.get((a, b))
                    if not ts: push(a, None)
                    for t in ts or ():
                        push(a, (t, b))
                elif g[0] in world.get(a, ()): push(a, g)
                elif leaves(a, b, *g): push(a, None)
        if d == 0:
            for c in byname: push(c, None)
        frontier = nxt; d += 1
    return depth


def state_gate(q):
    """the instance-state facts the JavaScript engine exports (resolution/instance-state.dl), shaped for reach_from"""
    has = lambda t: q("SELECT 1 FROM sqlite_master WHERE name=?", t)
    out = {'gate': {}, 'world': {}, 'alloc': {}, 'calloc': {}, 'copen': set()}
    if not has('ext_state_gate'): return out
    for a, f, t in q("SELECT DISTINCT c0, c1, c2 FROM ext_state_gate"): out['gate'].setdefault((a, f), set()).add(t)
    for m, t in q("SELECT DISTINCT c0, c1 FROM ext_state_world_of_gated"): out['world'].setdefault(m, set()).add(t)
    for t, f, s in q("SELECT DISTINCT c0, c1, c2 FROM ext_state_gate_alloc"): out['alloc'].setdefault((t, f), set()).add(s)
    for c, m, s in q("SELECT DISTINCT c0, c1, c2 FROM ext_state_call_alloc"): out['calloc'].setdefault((c, m), set()).add(s)
    out['copen'] = {(c, m) for c, m in q("SELECT DISTINCT c0, c1 FROM ext_state_call_open")}
    return out


def parent_up(edges, depth):
    """the chain read-back: `parent_up(q,a,b,t) :- reach(q,a,d), d>0, reach(q,b,d-1), edge(a,b,t)` — a is one hop
    further from the change than b, so following it from any reached node walks down to a seed.

    DEDUPED, and sorted. A Datalog relation is a set; the edge list is not — the same call edge appears once per
    row in call_edges, so a caller with five sites to the same callee produced the same parent_up row five times.
    The chain walk sorts candidates by tier and `sorted` is stable, so duplicates skew which parent a chain takes
    and, through that, how sure the answer says a test's route is.
    """
    return sorted({(a, b, t) for a, b, t in edges
                   if a in depth and b in depth and depth[a] and depth[a] == depth[b] + 1})


import re as _re
# ONE TEST CLASSIFICATION, read by the exporter (axiomcode-impact) and by every SQL answer here, so the two cannot
# disagree on what a test is.
TEST_DECOR = _re.compile(r'(^|\.)(\w*Test\w*|Fact|Theory|it|test)$')
# A FIXTURE runs around the tests of its scope, and TEAR-DOWN is one as much as set-up: an exception in JUnit's
# @AfterEach fails the test, one in @AfterAll fails the class, and MSTest's [TestCleanup] / [ClassCleanup] likewise.
# Only the set-up half was listed, so a change reached from a teardown counted 0 tests (#1417). The runners' names,
# as a language-neutral convention table: JUnit / TestNG @Before* / @After*, NUnit [SetUp] / [TearDown] /
# [OneTimeSetUp] / [OneTimeTearDown], MSTest [TestInitialize] / [TestCleanup] / [ClassInitialize] / [ClassCleanup] /
# [AssemblyInitialize] / [AssemblyCleanup] / [GlobalTestInitialize] / [GlobalTestCleanup], pytest @fixture.
FIXTURE_DECOR = _re.compile(r'^(Before\w*|After\w*|fixture|setup\w*|teardown\w*|OneTime(SetUp|TearDown)'
                            r'|(Global)?Test(Initialize|Cleanup)|(Class|Assembly)(Initialize|Cleanup))$', _re.I)
FIXTURE_NAMES = {'setUp', 'setUpClass', 'setup', 'setup_method', 'setup_class', 'setUpBeforeClass', 'beforeEach', 'beforeAll',
                 'tearDown', 'tearDownClass', 'teardown', 'teardown_method', 'teardown_class', 'tearDownAfterClass', 'afterEach', 'afterAll'}
# The `test*` NAMING convention carries the condition that the class is a test class -- JUnit 3 reads
# it on a TestCase subclass, pytest only on a class matching python_classes (`Test*`). Read without
# that condition it takes in a `@Bean` method of a nested @Configuration class and a method of a
# Python class named anything at all, neither of which a runner ever invokes as a test (#1181).
# Matched with search, not fullmatch: a mixin or base that only CONCRETE subclasses run --
# `RFC2616PolicyTestMixin`, `StorageTestMixin`, `TestBase` -- declares real tests, collected
# through a subclass named Test*. Anchoring the name dropped every one of them.
TEST_OWNER = _re.compile(r'(Test|Spec|ITCase)')
# a decoration that says the method is not a test the runner collects by its name:
#  - a dependency the framework builds (`@Bean`, `@Provides`; a pytest `@fixture` whatever its name: `def test_image()`
#    under it is built for the tests that request it, never collected, #1531);
#  - an OVERRIDE (#1419): the method implements a supertype's, so whoever holds the supertype calls it -- a JUnit 5
#    TestWatcher's `testSuccessful` / `testFailed`, a listener's `testStarted`. The naming convention finds a test
#    by its DECLARATION on a test class; a callback of an extension interface is named by that interface.
NON_TEST_DECOR = _re.compile(r'^(Bean|Configuration|Component|Provides|Produces|TestConfiguration|fixture|Override)$')
# a file the runner imports for its fixtures and hooks and never collects tests from
NON_TEST_FILE = _re.compile(r'(^|/)conftest\.py$')
_RET_TYPE = _re.compile(r'\)\s*:\s*(.+)$')
# NO RUNNER OF THESE LANGUAGES COLLECTS A FUNCTION BY ITS NAME: node:test, jest, vitest and mocha run the callback handed
# to test(…) / it(…), which the registrar rule finds on the declaration's own line. Read by name, a helper beside the
# tests (`export function testApp()` in test/harness.js) was a test, counted as "1 test" in a file no runner collects.
_JS_FILE = _re.compile(r'\.(?:[cm]?[jt]sx?)$')
# a module-level Python function is collected only from a file the runner collects (pytest's python_files, unittest's
# test*.py): a `def test_client()` in tests/helpers.py is a helper the tests import
_PY_COLLECTED = _re.compile(r'(^|/)(test[^/]*|[^/]*_tests?)\.py$')


def _module_level_helper(name, owner, file):
    """a callable named like a test that no runner of its language collects by that name"""
    f = file or ''
    if _JS_FILE.search(f): return True
    if f.endswith('.py') and not owner: return not _PY_COLLECTED.search(f) or not (name or '').startswith('test')
    return False


def _short_decoration(d):
    return (d or '').split('.')[-1]


def is_fixture_decoration(d):
    return bool(FIXTURE_DECOR.match(_short_decoration(d)))


def is_test_decoration(d):
    """a decoration that marks its method as a test: @Test, [TestMethod], [Fact]. A set-up or tear-down attribute that
    happens to contain the word (MSTest's [TestInitialize], [TestCleanup]) is a fixture, not a test (#1502)."""
    return bool(TEST_DECOR.search(d or '')) and not is_fixture_decoration(d)


def named_test(name, decs, owner, file, signature):
    """the `test*` / `it*` naming convention, with the condition it actually carries: no owning type (a bare pytest
    function, a module-level `function testX()`), or a type that is a test class; and no decoration that says the
    method is something else (NON_TEST_DECOR)."""
    if not (name or '').startswith(('test', 'it')): return False
    if any(NON_TEST_DECOR.match(_short_decoration(d)) for d in decs or ()): return False
    if NON_TEST_FILE.search(file or ''): return False
    if _module_level_helper(name, owner, file): return False
    own = (owner or '').split('.')[-1]
    if own and not TEST_OWNER.search(own): return False
    # JUnit 3 reads the convention on `public void testX()`. A method that DECLARES a return
    # type and it is not void is a helper the tests call -- `private Method[] testFoo()`.
    # Languages whose signatures declare no return type are unaffected by this.
    r = _RET_TYPE.search(signature or '')
    return not r or r.group(1).strip() in ('void', 'Unit', 'None')


def is_test_callable(name, decs, owner, file, signature, derived=()):
    """a test the runner collects: a test decoration (by its name, or a marker declared in the repository that carries
    one: derived_test_markers), or the naming convention under its condition"""
    return any(test_decoration(d, derived) for d in decs or ()) or named_test(name, decs, owner, file, signature)


def is_fixture_callable(name, decs):
    """a callable the runner runs before or after the tests of its scope, by its name or its decoration"""
    return name in FIXTURE_NAMES or any(is_fixture_decoration(d) for d in decs or ())


def _attr_stem(n):
    """a C# attribute's name as written on a member: `[SlowFact]` for `SlowFactAttribute`"""
    return n[:-len('Attribute')] if n.endswith('Attribute') and len(n) > len('Attribute') else n


def derived_test_markers(q):
    """the simple names of the decorations declared IN THIS REPOSITORY that mark a test although their own name does not
    say so: a Java annotation type meta-annotated with a test marker (JUnit 5's composed `@interface IntegrationCase`
    carrying `@Test`), and a C# attribute class derived from one (`SlowFactAttribute : FactAttribute`), transitively.
    The runner reads the meta-annotation or the base, so a method under either runs as a test; read by name alone it
    was a helper, and what it reached was credited to a sibling test (#1418, #1497).

    Only declarations that ARE a decoration's type count: a Java type of the annotation category, a C# class named
    *Attribute. A type that merely has Test in its own decorations or bases (a test class, a TestCase subclass) is
    not a marker, and an annotation that carries no test marker (`@Audited`) stays what its name says."""
    marks = {}                                              # declared marker name -> names it is built from
    if _has(q, 'types') and _has(q, 'symbols') and _has(q, 'decorations'):
        for n, d in q("""SELECT t.name, d.name FROM types t JOIN symbols s ON s.type_id = t.id AND s.method_id IS NULL
                         JOIN decorations d ON d.owner_id = s.id WHERE t.category LIKE 'ANNOTATION%'"""):
            if n and d: marks.setdefault(n, set()).add(d.split('.')[-1])
    if _has(q, 'types') and _has(q, 'type_refs'):
        spans = {}
        for n, f, a, b in q("""SELECT name, file_path, start_line, end_line FROM types
                               WHERE name LIKE '%Attribute' AND file_path IS NOT NULL AND start_line > 0"""):
            spans.setdefault(f, []).append((a, b or a, n))
        if spans:
            for base, f, ln in q("SELECT name, file, line FROM type_refs WHERE context = 'BASE_LIST' AND file IS NOT NULL"):
                # the base list is written in the header of the innermost type declared at or above its line
                own = max(((a, n) for a, b, n in spans.get(f, ()) if a <= ln <= b), default=None)
                if own and base: marks.setdefault(own[1], set()).add(base.split('.')[-1].split('<')[0])
    if not marks: return set()
    def is_marker(n, found):
        # a set-up or tear-down marker that contains the word ([TestInitialize]) is a fixture, not a test (#1502)
        return n in found or _attr_stem(n) in found or is_test_decoration(_attr_stem(n))
    found, grew = set(), True
    while grew:
        grew = False
        for n, via in marks.items():
            if n not in found and any(is_marker(v, found) for v in via):
                found.add(n); grew = True
    return found | {_attr_stem(n) for n in found}


def test_decoration(name, derived=()):
    """whether a decoration, as written on a method, marks it as a test: by its name, or as a marker declared here"""
    return is_test_decoration(name) or (name or '').split('.')[-1] in derived


TEST_REGISTRAR = re.compile(r'\b(it|test|bench)\s*(\.\w+)*\s*(\.\w+)?\s*[(<`]')
EACH_TABLE = re.compile(r'\b(it|test|bench|describe)\s*\.\s*each\b')
# a line that STARTS with a function value: the callable is an argument continued from a call opened above it
ARG_LINE_CALLABLE = re.compile(r'^\s*(?:async\s+)?(?:function\b|\(|[A-Za-z_$][\w$]*\s*=>)')


def registrar_spans(rows, lines):
    """{file: [(start, end)]} of the multi-line calls whose first line names a test registrar — `it(` / `test.each(rows)(`
    with the name and the body on lines of their own, the shape a formatter gives a long test name. `rows` are
    (file, start_line, end_line) of call sites, the file already relative."""
    out = {}
    for f, a, b in rows:
        if not f or not a or not b or b <= a: continue
        L = lines(f)
        if a - 1 < len(L) and TEST_REGISTRAR.search(L[a - 1]): out.setdefault(f, []).append((a, b))
    return out


def continued_registrar_arg(f, ln, lines, spans, calls):
    """whether the anonymous callable declared at `f`:`ln` is an argument of a test registrar call opened on an EARLIER
    line: its own line starts with the function value, and the innermost call spanning that line, among those opened
    above it, is a registrar call. Innermost, so a callback handed to `waitFor(` inside a test body stays a callback.
    `calls` is {file: [(start, end)]} of every multi-line call site, `spans` the registrar subset."""
    if f not in spans: return False
    L = lines(f)
    if not (ln - 1 < len(L) and ARG_LINE_CALLABLE.match(L[ln - 1])): return False
    inner = min(((a, b) for a, b in calls.get(f, ()) if a < ln <= b), key=lambda s: s[1] - s[0], default=None)
    return inner is not None and inner in spans[f]


# A SCRIPT TEST: a file under the test tree that calls no test framework and is run as a program — `test/run.js`
# calling `runCase(...)` at top level, a `tests/check.py` with its own main guard. Its module IS the test: impact walked
# to it and labelled it [test], then counted "0 of 0", and test-impact said no test reaches the change. A file that
# declares a framework test is its runner's; one that exports (a helper), sits in a fixture or support directory, or
# is a runner's setup or config file is not run on its own. Nor is test DATA: the inputs a test reads (a case
# directory, a fixture project with its own src/, a corpus) and the tooling beside the tests (tools/, bin/, a harness)
# lie under a test tree too, and on one repository they were two thirds of what the rule matched before it said so.
PY_SCRIPT_MAIN = re.compile(r'^if\s+__name__\s*==\s*[\'"]__main__[\'"]\s*:', re.M)
JS_EXPORTS = re.compile(r'^\s*(?:export\s|module\.exports\b|exports\.[\w$]+\s*=)', re.M)
JS_FRAMEWORK = re.compile(r'(?<![\w$.])(?:describe|it|test|bench|suite|context)\s*(?:\.\s*\w+\s*)*\(')
JS_SCRIPT_EXT = ('.js', '.mjs', '.cjs', '.jsx', '.ts', '.mts', '.cts', '.tsx')
NOT_A_SCRIPT = re.compile(r'(^|/)(fixtures?|__fixtures__|__mocks__|mocks?|helpers?|support|utils?|setup|tools?|bin|harness'
                          r'|test-?data|test_data|data|cases|corpus|samples?|examples?|resources|projects?|node_modules|vendor)(/|$)'
                          r'|(^|/)(tests?|specs?|__tests__)/(.+/)?src/'
                          r'|(^|/)[^/]*(setup|config|conftest|globals?|\.d)\.[^/]+$', re.I)


def script_test_file(rel, text):
    """whether the test-tree file `rel`, with source `text`, is a script test: run as a program, no framework."""
    if not rel or not text or NOT_A_SCRIPT.search(rel): return False
    if rel.endswith('.py'):
        return PY_SCRIPT_MAIN.search(text) is not None
    if rel.endswith(JS_SCRIPT_EXT):
        return not JS_EXPORTS.search(text) and not JS_FRAMEWORK.search(text)
    return False


# Being a script test says it is a test (counted, selected), not what runs it. Only a file that guards its own entry
# (`require.main === module`, `import.meta.main`, `__name__ == '__main__'`) says it is meant to run under its bare
# interpreter; an unguarded one with no package script or usage line naming it is said to be run by nothing (#1570),
# never handed to an interpreter the project may not have (tsx).
JS_SCRIPT_MAIN = re.compile(r'\brequire\.main\s*===?\s*module\b|\bmodule\s*===?\s*require\.main\b|\bimport\.meta\.main\b')


def script_main_guard(rel, text):
    """whether the script test `rel` guards its own entry, so its interpreter is the command that runs it"""
    if not text: return False
    if rel.endswith('.py'): return PY_SCRIPT_MAIN.search(text) is not None
    return rel.endswith(JS_SCRIPT_EXT) and JS_SCRIPT_MAIN.search(text) is not None


def script_tests(rows, text_of, tm):
    """the module symbols among `rows` ((id, kind, file) of is_test symbols) that are script tests; a file holding a
    test in `tm` is its framework's, never a script"""
    tm_files = {f for i, k, f in rows if i in tm}
    return {i for i, k, f in rows if k == 'module' and f not in tm_files and script_test_file(f, text_of(f))}


def _test_sets(q, lines=None, rel=None):
    """test_method and fixture, the same two sets the exporter builds — the distinction the whole test layer rests on.

    A TEST is is_test, a method or function, and either carries a @Test-shaped decoration (Test, TestMethod,
    TestCase, and the Fact / Theory this ecosystem marks one with — #1082) or is named test*/it*.
    A helper in a test file (`_assertAsBigInteger`) is neither, so it is not a test: it is a CARRIER, and the tests
    it brings are the ones declared beside it. Counting every is_test callable as a test returned the helpers and
    lost the seven @Test methods they carry.
    A FIXTURE is a test type, a constructor or module, a known setUp / tearDown name, or a set-up or tear-down
    decoration (Before* / After* / fixture / setup* / TestInitialize ...: FIXTURE_DECOR).

    A jest / vitest / mocha test is an ANONYMOUS callable handed to it(…) / test(…) / bench(…), so the name test
    above it is the registrar's, not the callable's. Without that second leg the test layer of a JS or TS bundle
    is all but empty — and the shown DENOMINATOR is read from the exported facts, not from here, so the answer
    still says "N of 2846 test method(s)" and looks merely low rather than broken.
    """
    dec = {}
    for oid, name in q("SELECT owner_id, name FROM decorations") if _has(q, 'decorations') else []:
        dec.setdefault(oid, []).append(name or '')
    tm, fx = set(), set()
    derived = derived_test_markers(q) if dec else set()     # a composed / derived test marker declared here (#1418)
    for sid, name, kind, mid, tid, owner, f, sig in q("SELECT id, name, kind, method_id, type_id, owner, file, signature FROM symbols WHERE is_test=1"):
        d = dec.get(sid, ())
        # the exporter's own rule (is_test_callable): a test decoration (by its name, or a composed / derived marker
        # declared here), or the test* name under its condition. The name alone, read with no owner condition, counted
        # a TestWatcher's testFailed callback as a test (#1419)
        if mid and kind in ('method', 'function') and is_test_callable(name, d, owner, f, sig, derived):
            tm.add(sid)
        if (tid and not mid) or kind in ('constructor', 'module') or is_fixture_callable(name, d):
            fx.add(sid)
    # …and the anonymous ones, named as tests by the registrar written on their own declaration line
    if lines is not None:
        # the parameterised form (`test.each` + a template table) writes the arrow after the closing backtick, on a
        # line naming no registrar, so it needs the call site's span rather than the line — same rule as the
        # exporter's, including reading the span's first line to confirm the receiver the call site does not carry
        tables = []
        for fp, a, b in (q("""SELECT file_path, start_line, end_line FROM call_sites
                              WHERE kind = 'TAGGED_TEMPLATE_CALL' AND callee_name = 'each' AND start_line > 0""")
                         if _has(q, 'call_sites') else []):
            f = rel(fp) if rel else fp; L = lines(f)
            if a - 1 < len(L) and EACH_TABLE.search(L[a - 1]): tables.append((f, a, b or a))
        anon = [r for r in q("""SELECT id, name, file, line FROM symbols
                                WHERE is_test=1 AND method_id IS NOT NULL AND file IS NOT NULL AND line > 0""")
                if (r[1] or '').startswith('<')]
        calls = {}
        tfiles = {r[2] for r in anon}
        for fp, a, b in (q("""SELECT file_path, start_line, end_line FROM call_sites
                              WHERE start_line > 0 AND end_line > start_line""") if _has(q, 'call_sites') else []):
            f = rel(fp) if rel else fp
            if f in tfiles: calls.setdefault(f, []).append((a, b))
        spans = registrar_spans([(f, a, b) for f, s in calls.items() for a, b in s], lines)
        for sid, name, f, ln in anon:
            L = lines(f)
            if ln - 1 < len(L) and TEST_REGISTRAR.search(L[ln - 1]): tm.add(sid)
            elif any(tf == f and a <= ln <= b for tf, a, b in tables): tm.add(sid)
            elif continued_registrar_arg(f, ln, lines, spans, calls): tm.add(sid)
        rows = q("""SELECT id, kind, file FROM symbols WHERE is_test=1 AND method_id IS NOT NULL AND file IS NOT NULL""")
        st = script_tests([tuple(r) for r in rows], lambda f: '\n'.join(lines(f)), tm)
        tm |= st; fx -= st
    return tm, fx


def tests_reaching(q, depth, sets=None, every=False):
    """test_hit: a test whose own body reaches the change, one a reached fixture runs before it, or one declared
    beside a reached carrier in a test file. Returns {test_id: (hops, via)} at the nearest hop.

    Keyed on `methods.owner_type_id`, never on `symbols.owner`, which is a DISPLAY: this bundle has two distinct
    UserProfileTest classes in different files, and matching by name merged their tests.

    Read from three maps built once. Asking the database per reached node cost 8.07 s on a hub target that
    reaches 28,080, against 0.16 s for all of it — the query was not slow, the loop around it was.
    """
    if not depth: return {}
    tm, fx = sets or _test_sets(q)
    # The exporter resolves an owner through `tid_of = {display: type_id}` built with setdefault — FIRST id wins —
    # so two distinct classes that share a display collapse to one type, and the rules inherit that. This bundle
    # has two SecureRedirectUrisEnforcerExecutorTest classes in different modules, only one of which extends
    # AbstractKeycloakTest; the rules attribute the other one's 22 tests to it anyway. Keying on the real
    # owner_type_id is strictly more precise and therefore does NOT match, so the same collapse is reproduced here.
    # (Worth fixing in the exporter — but it is a behaviour change, not a port.)
    tid_of = {}
    for disp, tid in q("SELECT display, type_id FROM symbols WHERE type_id IS NOT NULL"): tid_of.setdefault(disp, tid)

    def owner_tid(disp):
        """the exporter's own owner resolution: walk the display up until a type answers, so `Enum.CONSTANT.run`
        and an `<anon>` body land on the nearest enclosing type instead of on nothing."""
        while disp:
            if disp in tid_of: return tid_of[disp]
            disp = disp.rsplit('.', 1)[0] if '.' in disp else ''
        return None

    owner_id, file_of, kind_of = {}, {}, {}
    # the SAME row set `decl_file` is built from — g.sym is
    #   {r['id']: r for r in SELECT * WHERE method_id IS NOT NULL OR type_id IS NOT NULL}
    # so an id appearing in several files takes its file from the last row OF THAT SET. Reading every row instead
    # lets a different row win, and for ids that collide across files (a subclass test sharing a base's display)
    # that collapsed thousands of tests onto one file — 5,170 test hits that do not exist.
    for sid, f, knd, tid, mid, owner, disp in q("""SELECT id, file, kind, type_id, method_id, owner, display
                                                   FROM symbols WHERE method_id IS NOT NULL OR type_id IS NOT NULL"""):
        file_of[sid] = f; kind_of[sid] = knd
        # `member(t,m,…)` / `owner(m,t)` exist only for a symbol that is a method AND carries an owner — the
        # exporter writes no owner row for a type. That is what keeps rule 443 off type fixtures; see below.
        if mid and owner:
            t = owner_tid(owner)
            if t: owner_id[sid] = t
    tests_by_owner, tests_by_file = {}, {}
    for t in tm:
        o = owner_id.get(t)
        if o: tests_by_owner.setdefault(o, []).append(t)
        if file_of.get(t): tests_by_file.setdefault(file_of[t], []).append(t)
    # scope(t,s): t itself, then every type that extends or nests inside it — a fixture on a base class runs
    # before the tests of all its subclasses.
    # `scope(t,t)` · `scope(t,s) :- scope(t,u), extends(s,u)` · `scope(t,s) :- scope(t,u), nested(s,u)` — both
    # the subtype closure AND the nested-type one. Ancestors alone lost 22 tests declared in inner classes.
    subs = {}
    if _has(q, 'type_ancestors'):
        for tid, aid in q("SELECT type_id, ancestor_type_id FROM type_ancestors"):
            if tid != aid: subs.setdefault(aid, []).append(tid)
    if _has(q, 'nesting'):
        for inner, outer in q("SELECT type_id, outer_type_id FROM nesting"):
            if inner and outer and inner != outer: subs.setdefault(outer, []).append(inner)
    # close it: a subtype of a nested type (and vice versa) is still in scope
    for k in list(subs):
        seen, stack = set(subs[k]), list(subs[k])
        while stack:
            u = stack.pop()
            for v in subs.get(u, ()):
                if v not in seen: seen.add(v); stack.append(v)
        subs[k] = list(seen)
    test_files = {file_of[t] for t in tm if file_of.get(t)}
    istype = {r[0] for r in q("SELECT id FROM symbols WHERE type_id IS NOT NULL AND method_id IS NULL")}
    # `every=True` returns EVERY (test, hops, via) the rules derive — test_hit is not one row per test: a test
    # reached by its own body and by two fixtures is three rows, and the answer classifies routes from all of
    # them. test_near is the nearest of those, which is what the dict form gives.
    out = {}; rows = set()
    def put(m, d, via):
        rows.add((m, d, via))
        if m not in out or d < out[m][0]: out[m] = (d, via)
    for sid, d in depth.items():
        if sid in tm: put(sid, d, '')
        if sid in fx:
            # 443 — a fixture METHOD: its owner, every subtype and every nested type run it before their own
            #       tests.  `… fixture(fx), owner(fx,t), scope(t,s), member(s,m,_,_) …`
            o = owner_id.get(sid)
            for key in ([o] + subs.get(o, [])) if o else []:
                for m in tests_by_owner.get(key, ()): put(m, d, sid)
            # 444 — a fixture TYPE (a test class is itself a fixture): only its OWN members, no scope walk, and
            #       keyed on the symbol id because that is what `typ(fx,_,_), member(fx,m,_,_)` unifies on.
            #       Handing type fixtures the 443 scope walk instead attributed every subclass's tests to the
            #       base: 3,676 phantom hits through AbstractKeycloakTest alone on this bundle.
            if sid in istype:
                for m in tests_by_owner.get(sid, ()): put(m, d, sid)
        if sid not in tm and (kind_of.get(sid) in ('class', 'module') or sid in fx or file_of.get(sid) in test_files):
            for m in tests_by_file.get(file_of.get(sid), ()): put(m, d, sid)
    return rows if every else out


def _has(q, table):
    try: return bool(q("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", table))
    except Exception: return False


def field_decl_type(line, name):
    """the type written on a field's declaration line, as a simple name: `private final Store store;`, `IStore _store;`,
    `store: Store`. None where the line does not say. The impact exporter's `field_type` fact reads the same pattern."""
    m = re.search(rf'([A-Za-z_$][\w$.]*)\s*(?:<[^;=]*>)?\s*(?:\[\s*\])*\s+{re.escape(name)}\s*[;=,)]', line)
    if m: return m.group(1).split('.')[-1]
    m = re.search(rf'{re.escape(name)}\s*:\s*([A-Za-z_$][\w$.]*)', line)
    return m.group(1).split('.')[-1] if m else None


def bean_injections(q):
    """(bean type, receiver) for every injection point the engine wired to ONE bean (`ext_di_edge` known_bean / xml_ref):
    a field injection's receiver is the type declaring it, a constructor or setter injection's is the method. Keyed on
    the bean the container hands over, not the declared type of the point: an `@Autowired Store store` wired to
    `JdbcStore` receives the JdbcStore bean, and read by the declared type alone the proxy rule said its caller
    "obtained the instance itself" (#1384)."""
    if not (_has(q, 'ext_di_edge') and _has(q, 'ext_inject_point')): return []
    return sorted({(bt, tgt) for bt, tgt in q("""SELECT d.c4, COALESCE(s.id, o.id) FROM ext_di_edge d
                                                  JOIN ext_inject_point i ON i.c1 = d.c0
                                                  LEFT JOIN symbols s ON s.method_id = i.c4
                                                  LEFT JOIN symbols o ON o.type_id = i.c3 AND o.method_id IS NULL
                                             WHERE d.c5 IN ('known_bean', 'xml_ref') AND d.c4 NOT IN ('', '-')
                                               AND COALESCE(s.id, o.id) IS NOT NULL""") if bt and tgt})


def via_base_rows(q, lines=None, stubs=frozenset(), only=None):
    """The callers that reach a declaration through a base declaration it is override-equivalent to (#1542).

    Returns (rows, sites): rows are (caller, declaration, why, cert, raw file, line, the callee of the engine's edge at
    that site, which is what `verified:` looks up), and `sites` the (caller, declaration, raw file, line) whose plain
    `calls it` row a row here replaces. `only`: the declarations asked about.

    A call site is TYPED ON A BASE b when the engine's targets there are b and overrides of b only, or b alone:
      · for b itself, a multi_inferred edge is the call the code names, so it is `calls it`, resolved;
      · for each override m the engine kept at that site (every override of b when b is the only target), it is
        "calls it (via the interface)": resolved when m is the only thing that can run there (b has no body and one
        override), one of a set otherwise. An override the engine left OUT of the site's set gets nothing, so a caller
        whose receiver resolves to a sibling implementation never becomes a caller of this one.
    A call the engine NARROWED to one override o (an injected field whose bean it resolved) names b in the source but
    carries no edge to b: that caller is a caller of b when the receiver it reads there is a field declared with b's
    type. Without it, `impact` on the interface method said nothing depended on it (#1542)."""
    if not (_has(q, 'call_edges') and _has(q, 'call_sites')): return [], set()
    pairs, shape_only = set(), set()
    if _has(q, 'overrides'):
        pairs |= {(b, o) for b, o in q("SELECT method_id, overriding_method_id FROM overrides")}
    if _has(q, 'dispatch_candidates'):
        declared = set(pairs)
        for b, o, basis in q("SELECT base_method_id, candidate_method_id, basis FROM dispatch_candidates WHERE basis <> 'value'"):
            pairs.add((b, o))
            (shape_only if basis == 'structural' else declared).add((b, o))
        shape_only -= declared                  # a shape match nobody declared is never the one thing that runs
    down = collections.defaultdict(set)
    for b, o in pairs:
        if b and o and b != o: down[b].add(o)
    if not down: return [], set()
    subs = {}
    for b in down:                                            # every override of b, through intermediate bases too
        seen, stack = set(), list(down[b])
        while stack:
            x = stack.pop()
            if x in seen or x == b: continue
            seen.add(x); stack += down.get(x, ())
        subs[b] = seen
    up = collections.defaultdict(set)
    for b, os_ in subs.items():
        for o in os_: up[o].add(b)
    want = set(subs) | set(up) if only is None else set(only) | {b for m in only for b in up.get(m, ())} | \
        {o for m in only for o in subs.get(m, ())}
    if not want: return [], set()
    kind_of = {}
    def base_kind(b):
        if b not in kind_of:
            r = q("SELECT owner FROM symbols WHERE id=?", b); o = r[0][0] if r and r[0][0] else None
            k = q("SELECT kind FROM symbols WHERE display=? AND type_id IS NOT NULL AND method_id IS NULL", o) if o else []
            kind_of[b] = (k[0][0] if k else '', (o or '').split('.')[-1])
        return kind_of[b]
    by_site = collections.defaultdict(dict); where = {}
    wl = sorted(want)
    for i in range(0, len(wl), 500):
        chunk = wl[i:i + 500]; ph = ','.join('?' * len(chunk))
        for sid, c, m, t, f, l, sc, el, ec in q(f"""SELECT e.call_site_id, e.caller_id, e.callee_method_id, e.tier, s.file_path,
                                                s.start_line, s.start_column, s.end_line, s.end_column
                                         FROM call_edges e JOIN call_sites s ON s.id = e.call_site_id
                                         WHERE e.call_site_id IN (SELECT call_site_id FROM call_edges WHERE callee_method_id IN ({ph}))
                                           AND e.callee_provenance = 'client' AND e.callee_method_id IS NOT NULL""", *chunk):
            if sid in stubs: continue
            by_site[sid][m] = t; where[sid] = (c, f or '', l or 0, sc or 0, el or l or 0, ec or 0)
    ftype = {}
    def recv_types(c, sp):
        """the declared types of the fields caller c reads inside the call's span"""
        if not (lines and _has(q, 'field_access')): return set()
        out = set()
        for fid, fl, fc in q("SELECT field_id, start_line, start_column FROM field_access WHERE caller_id=? AND access='read'", c):
            if not (fid and fl) or not ((sp[0], sp[1]) <= (fl, fc or 0) <= (sp[2], sp[3] or 10 ** 6)): continue
            if fid not in ftype:
                r = q("SELECT name, file, line FROM symbols WHERE id=?", fid)
                ln = ''
                if r and r[0][1] and r[0][2]:
                    L = lines(r[0][1]) or []; ln = L[r[0][2] - 1] if r[0][2] <= len(L) else ''
                ftype[fid] = field_decl_type(ln, r[0][0]) if r and r[0][0] else None
            if ftype[fid]: out.add(ftype[fid])
        return out
    sure = ('resolved', 'one of a set')
    rows, sites = [], set()
    for sid, T in by_site.items():
        c, f, l, sc, el, ec = where[sid]
        if any(ax_edges.direct_cert(t) not in sure for t in T.values()): continue
        typed_on = [b for b in T if b in subs and set(T) - {b} <= subs[b]]
        for b in typed_on:
            if T[b] == 'multi_inferred':
                rows.append((c, b, 'calls it', 'resolved', f, l, b)); sites.add((c, b, f, l))
            bk, _bn = base_kind(b)
            n = len(subs[b]) + (0 if bk.lower() in ax_edges.BODILESS_BASE else 1)
            others = set(T) - {b}
            for m in subs[b]:
                if others and m not in others: continue
                sole = n == 1 and (b, m) not in shape_only
                rows.append((c, m, ax_edges.via_base_why(bk), 'resolved' if sole else 'one of a set', f, l, m if m in T else b))
                sites.add((c, m, f, l))
        if typed_on or len(T) != 1: continue
        (o, t), = T.items()
        if t == 'multi_inferred' or not up.get(o): continue
        rt = None
        for b in sorted(up[o]):
            bk, bn = base_kind(b)
            if not bn: continue
            if rt is None: rt = recv_types(c, (l, sc, el, ec))
            if bn in rt: rows.append((c, b, ax_edges.via_base_why(bk), ax_edges.direct_cert(t), f, l, o))
    return rows, sites


def callers_via_base(q, mids, lines=None):
    """{method id: {caller symbol id}}: the callers `via_base_rows` finds for each of `mids`, the ones that reach it
    through a base declaration it is override-equivalent to (an interface-typed field, a base-class call). call_edges
    alone does not hold them for a base the engine narrowed to its one bean, so a count read from call_edges said
    `← 0` for an interface method `impact` listed three callers of (#1542). Every surface that counts callers adds
    these, so the count and the impact rows agree."""
    out = collections.defaultdict(set)
    if not mids: return out
    try: rows, _ = via_base_rows(q, lines, frozenset(), set(mids))
    except Exception: return out
    want = set(mids)
    for c, m, *_ in rows:
        # a method calling its own base (`super().solve()`) is not a caller of itself
        if m in want and c and c != m: out[m].add(c)
    return out


# ── why nothing in the graph calls it: ONE reader for every surface ─────────────────────────────────────────────
# The Read/Grep hooks, impact's `next:` and --delete verdict, and path's empty-upstream note each used to work out
# on their own why a method has no caller, and they disagreed on the same method: the hook said
# `? framework (@cache.memoize)` where impact counted 4 callers by name, impact named a library base where the hook
# named the annotation. Each surface now words what this reader returns, and nothing else.
#
# A DECORATION THAT WRAPS IS NOT A REASON. The name a caller writes still reaches a wrapped function: a cache, a
# permission check, a property, a decorator this repository defines around its own functions. Only a decoration a
# framework READS (an annotation, a registration, a hook) says something outside the code calls it. The list below is
# the decorations that change nothing about who calls the declaration, compiler checks included.
INERT_DECORATIONS = frozenset({
    # compiler checks and documentation
    'Override', 'SuppressWarnings', 'Deprecated', 'Serial', 'FunctionalInterface', 'SafeVarargs', 'Documented',
    'Retention', 'Target', 'Inherited', 'Obsolete', 'Serializable', 'Flags', 'Pure', 'MethodImpl', 'AttributeUsage',
    'Generated', 'GeneratedCode', 'CompilerGenerated', 'ExcludeFromCodeCoverage', 'DebuggerStepThrough',
    'DebuggerNonUserCode', 'DebuggerDisplay', 'DebuggerHidden', 'CallerMemberName', 'CallerFilePath', 'CallerLineNumber',
    'override', 'overload', 'final', 'abstractmethod', 'deprecated', 'CheckReturnValue', 'VisibleForTesting',
    # nullness
    'Nullable', 'NonNull', 'Nonnull', 'NotNull', 'CheckForNull', 'NotNullWhen', 'MaybeNullWhen', 'AllowNull', 'DisallowNull',
    # members the compiler writes, and wrappers the caller still calls by name
    'staticmethod', 'classmethod', 'property', 'cached_property', 'hybrid_property', 'wraps', 'lru_cache', 'cache',
    'cached', 'memoize', 'dataclass', 'setter', 'getter', 'deleter',
    'total_ordering', 'contextmanager', 'asynccontextmanager',
    'Getter', 'Setter', 'Data', 'Builder', 'ToString', 'EqualsAndHashCode', 'AllArgsConstructor', 'NoArgsConstructor',
    'RequiredArgsConstructor', 'Slf4j', 'Log4j2', 'Value',
})
BASE_CONTEXTS = ('BASE_LIST', 'BASE_CLASS', 'SUPER_TYPE', 'IMPLEMENTS_INTERFACE')
_NOT_A_BASE = {'object', 'Object', 'string', 'String', 'int', 'bool', 'long', 'double', 'float', 'decimal', 'byte', 'char', 'short'}


def decoration_name(n):
    """`@app.route("/x")` -> `route`, `HttpGetAttribute` -> `HttpGet`: the simple name a decoration is known by"""
    n = (n or '').lstrip('@').split('(')[0].split('.')[-1]
    return n[:-len('Attribute')] if n.endswith('Attribute') and len(n) > len('Attribute') else n


def library_bases(q, s):
    """the base types written on type symbol `s` (a dict with type_id, file, line, end_line) that the graph does not
    declare: a library ancestor the engine resolved (types.provenance <> 'client'), a base the Python engine could not
    resolve (ext_type_base_unresolved), or a base written in the header that no client type carries (C#'s BASE_LIST,
    which the parser could not resolve). Only the type's OWN header: a base written on a nested type is the nested one's."""
    if not s: return []
    out = []
    if s.get('type_id') and _has(q, 'type_ancestors') and _has(q, 'types'):
        out += [r[0] for r in q("""SELECT DISTINCT x.name FROM type_ancestors a JOIN types x ON x.id = a.ancestor_type_id
                                   WHERE a.type_id = ? AND x.provenance <> 'client' ORDER BY x.name""", s['type_id'])]
    if s.get('type_id') and _has(q, 'ext_type_base_unresolved'):
        out += [r[0] for r in q("SELECT DISTINCT c3 FROM ext_type_base_unresolved WHERE c1 = ? AND c3 <> '' ORDER BY c3", s['type_id']) if r[0]]
    if s.get('file') and s.get('line') and _has(q, 'type_refs'):
        end = s.get('end_line') or s['line']
        nested = [(r[0], r[1] or r[0]) for r in q("""SELECT line, end_line FROM symbols WHERE file = ? AND method_id IS NULL
                     AND type_id IS NOT NULL AND line > ? AND line <= ?""", s['file'], s['line'], end)]
        ph = ','.join('?' * len(BASE_CONTEXTS))
        for name, line in q(f"SELECT name, line FROM type_refs WHERE file = ? AND line BETWEEN ? AND ? AND context IN ({ph})",
                            s['file'], s['line'], end, *BASE_CONTEXTS):
            if any(a <= line <= b for a, b in nested): continue
            simple = re.split(r'[<(\[]', name or '')[0].split('.')[-1]
            if not simple or simple in _NOT_A_BASE: continue
            if _has(q, 'types') and q("SELECT 1 FROM types WHERE name = ? AND provenance = 'client' LIMIT 1", simple): continue
            out.append(name)
    simple = lambda b: re.split(r'[<(\[]', b or '')[0].split('.')[-1]
    return [b for b in dict.fromkeys(out) if simple(b) and simple(b) not in MARKER_BASES and simple(b) not in _NOT_A_BASE]


# a marker interface declares no method, so nothing calls a method THROUGH it
MARKER_BASES = ('Serializable', 'Cloneable', 'RandomAccess', 'Remote', 'EventListener')

# the order the reasons come in, strongest first. A surface that prints one prints the first. The call sites that write
# the name come BEFORE the two type-level reasons: those say only that a framework MAY enter the type (a `@Service` class,
# a class deriving from a library base whose methods the graph does not hold), and a `@Service` method its callers
# reach by name on an untyped receiver is called by them, not by the container.
NO_CALLER_KINDS = ('entry', 'test', 'registered', 'framework', 'overrides', 'by name', 'base', 'type decoration')


def _sym_row(q, i):
    r = q("SELECT id, name, display, kind, file, line, end_line, owner, is_test, method_id, type_id FROM symbols WHERE id = ?", i)
    if not r: return None
    k = ('id', 'name', 'display', 'kind', 'file', 'line', 'end_line', 'owner', 'is_test', 'method_id', 'type_id')
    return dict(zip(k, tuple(r[0])))


def type_parts(q, sid):
    """the symbol ids of every declaration of the type whose symbol is `sid`, that one first: the parts of a C#
    `partial class` are separate type symbols with one qualified name, and a base written on one part is the base of
    all of them. Two types that only share a display (an entity `Basket` and a view component `Basket` in another
    namespace) have different qualified names and stay apart."""
    r = q("SELECT qualified_name FROM symbols WHERE id = ?", sid)
    qn = r[0][0] if r else None
    if not qn: return [sid]
    return [sid] + [x[0] for x in q("""SELECT id FROM symbols WHERE qualified_name = ? AND method_id IS NULL
                                       AND type_id IS NOT NULL AND id <> ? ORDER BY id""", qn, sid)]


def owner_type_ids(q, s):
    """the symbol ids of the type that DECLARES member `s` (a symbols row as a dict), with its other partial parts,
    never another type that only shares its display. Two classes of one simple name in different namespaces or
    modules (an entity `Basket` and a view component `Basket`) have one display, so a join on the owner's display
    gave the member every base and decoration of both. The owner comes from the member's own row: the method's
    owner_type_id, else the type of that display whose span holds the member's line in the member's file. Only when
    neither tells them apart is every type of that display returned, as before."""
    own = s.get('owner') if s else None
    if not own: return []
    if s.get('method_id') and _has(q, 'methods'):
        r = q("SELECT owner_type_id FROM methods WHERE id = ?", s['method_id'])
        tid = r[0][0] if r else None
        if tid:
            ids = [x[0] for x in q("SELECT id FROM symbols WHERE type_id = ? AND method_id IS NULL ORDER BY id", tid)]
            if ids: return list(dict.fromkeys(p for i in ids for p in type_parts(q, i)))
    rows = [tuple(r) for r in q("""SELECT id, file, line, end_line FROM symbols
                                   WHERE display = ? AND method_id IS NULL AND type_id IS NOT NULL ORDER BY id""", own)]
    if len(rows) <= 1: return [r[0] for r in rows]
    f, ln = s.get('file'), s.get('line')
    inside = [(r[0], (r[3] or r[2]) - r[2]) for r in rows if f and ln and r[1] == f and r[2] and r[2] <= ln <= (r[3] or r[2])]
    if inside: return type_parts(q, min(inside, key=lambda x: x[1])[0])     # the innermost span holding the member
    return [r[0] for r in rows if f and r[1] == f] or [r[0] for r in rows]


def no_caller_reasons(q, mids):
    """{method id: [(kind, label, evidence)]}: why nothing in the graph calls each of `mids`, strongest first, in the
    order of NO_CALLER_KINDS. `evidence` is `file:line` where there is a line to read, else ''.

        entry            the engine's entry_points reason (http, scheduled, framework_hook …)   label: the reason
        test             a test method a runner calls                                             label: 'test'
        registered       its own decoration registers it under a string (`@router.post("/x")`)   label: '@X "key"'
        framework        a decoration on it that a framework reads, not a wrapper                 label: '@X'
        overrides        it overrides a method the graph does not contain (an override row to a
                         library method, or @Override with no base in the repository)              label: the base method, or ''
        by name          call sites write its name on a receiver the engine could not type        label: the count
        base             its type derives from a base the graph does not contain; whether it
                         overrides one of that base's methods cannot be told                     label: the base as written
        type decoration  a decoration a framework reads on its type                              label: '@X on Owner'

    A wrapper (INERT_DECORATIONS, or a decorator this repository declares) is never a reason and never hides the
    by-name count. The type-level reasons (base, type decoration) are skipped for a private, static or constructor
    member, which is never entered through its type. A method with no reason gets []."""
    out = {}; members = None
    has = {t: _has(q, t) for t in ('entry_points', 'decorations', 'methods', 'overrides', 'unresolved_sites', 'call_sites')}
    client_fn = {}
    def in_repo_decorator(name):
        """a decorator this repository declares as a function: it wraps, and the caller's name still reaches the body"""
        if name not in client_fn:
            client_fn[name] = bool(q("""SELECT 1 FROM symbols s JOIN methods m ON m.id = s.method_id
                                        WHERE s.name = ? AND m.provenance = 'client' LIMIT 1""", name)) if has['methods'] else False
        return client_fn[name]
    for mid in dict.fromkeys(mids):
        s = _sym_row(q, mid)
        if not s: out[mid] = []; continue
        rs = []
        if has['entry_points']:
            rs += [('entry', r[0], '') for r in q("SELECT reason FROM entry_points WHERE method_id = ? ORDER BY reason", mid)]
        if s.get('is_test') and not any(k == 'entry' and l == 'test' for k, l, _ in rs): rs.append(('test', 'test', ''))
        loc = lambda f, l: f"{f}:{l}" if f and l else ''
        decs = [(n, t, f, l) for n, t, f, l in q("SELECT name, text, file, line FROM decorations WHERE owner_id = ? ORDER BY line", mid)] \
            if has['decorations'] else []
        for n, t, f, l in decs:
            sn = decoration_name(n)
            if not sn or sn in INERT_DECORATIONS: continue
            shown = '@' + ((t or '').split('(')[0].strip().lstrip('@[') or (n or '')).rstrip(']')
            # the key a decoration registers it under, by the convention decoration_keys applies (none on a test)
            if not s.get('is_test') and members is None: members = ax_registration.member_names(q)
            keys = [] if s.get('is_test') else ax_registration.decoration_key_strings(t, n, members)
            if keys: rs.append(('registered', f'{shown} "{keys[0]}"', loc(f, l)))
            elif not in_repo_decorator(sn): rs.append(('framework', shown, loc(f, l)))
        row = q("SELECT kind, visibility, owner_type_id FROM methods WHERE id = ?", mid) if has['methods'] else []
        mkind, vis, owner_tid = (tuple(row[0]) if row else ('', '', None))
        member_only = any(k in (mkind or '').upper() for k in ('STATIC', 'CONSTRUCTOR', 'INITIALIZER')) \
            or (vis or '').upper() == 'PRIVATE' or s.get('kind') == 'constructor' \
            or (not vis and re.match(r'_(?!_\w*__$)', s.get('name') or '') is not None)
        if not member_only:
            lib = [r[0] for r in q("""SELECT COALESCE(sb.display, b.qualified_name) FROM overrides o JOIN methods b ON b.id = o.method_id
                                      LEFT JOIN symbols sb ON sb.method_id = b.id
                                      WHERE o.overriding_method_id = ? AND b.provenance <> 'client'""", mid)] if has['overrides'] else []
            if lib: rs.append(('overrides', sorted(lib)[0], ''))
            elif any(decoration_name(n) == 'Override' for n, *_ in decs) and not (has['overrides'] and q(
                    """SELECT 1 FROM overrides o JOIN methods b ON b.id = o.method_id
                       WHERE o.overriding_method_id = ? AND b.provenance = 'client' LIMIT 1""", mid)):
                rs.append(('overrides', '', ''))
            # the declaring type and its partial parts, not every type that shares the owner's display
            parts = owner_type_ids(q, s) if s.get('owner') else []
            if not parts and owner_tid:
                r = q("SELECT id FROM symbols WHERE type_id = ? AND method_id IS NULL LIMIT 1", owner_tid)
                parts = type_parts(q, r[0][0]) if r else []
            owners = [o for o in (_sym_row(q, i) for i in parts) if o]
            if owners and not any(k == 'overrides' for k, *_ in rs):
                first = {}                                            # each base once, at the part that writes it
                for o in owners:
                    for b in library_bases(q, o): first.setdefault(b, o)
                for b, o in list(first.items())[:2]: rs.append(('base', b, loc(o.get('file'), o.get('line'))))
            for own in owners:
                if has['decorations']:
                    for n, t, f, l in q("SELECT name, text, file, line FROM decorations WHERE owner_id = ? ORDER BY line", own['id']):
                        sn = decoration_name(n)
                        if not sn or sn in INERT_DECORATIONS or in_repo_decorator(sn): continue
                        shown = '@' + ((t or '').split('(')[0].strip().lstrip('@[') or (n or '')).rstrip(']')
                        rs.append(('type decoration', f"{shown} on {own['display']}", loc(f, l)))
        if s.get('name') and has['unresolved_sites'] and has['call_sites']:
            # joined on the caller too: unresolved_sites is keyed (caller_id, call_site_id), and on the site alone the join
            # scanned the whole table for every method (3.5 s for 10 methods on a 200 MB graph)
            # a call on a package's value is no by-name caller (ax_edges.library_receiver_sites)
            lib = " AND cs.id NOT IN (SELECT c0 FROM ext_library_receiver)" if _has(q, 'ext_library_receiver') else ''
            n = q("""SELECT count(*) FROM call_sites cs JOIN unresolved_sites u ON u.caller_id = cs.caller_id AND u.call_site_id = cs.id
                     WHERE cs.callee_name = ? AND cs.kind NOT IN ('new', 'anon_new', 'DECORATOR_APPLICATION')""" + lib, s['name'])[0][0]
            if n: rs.append(('by name', str(n), ''))
        order = {k: i for i, k in enumerate(NO_CALLER_KINDS)}
        out[mid] = sorted(dict.fromkeys(rs), key=lambda r: order[r[0]])     # stable within a kind: source order
    return out


def no_caller_label(kind, label):
    """one reason as the hooks print it after `←`: `entry (http)`, `? framework (@Scheduled)`, `0 resolved, 3 by name`"""
    if kind in ('entry', 'test'): return f"entry ({label})"
    if kind == 'by name': return f"0 resolved, {label} by name"
    if kind == 'registered': return f"? framework ({label})"
    if kind == 'overrides': return f"? framework (overrides {label or 'a library method'})"
    if kind == 'base': return f"? framework (extends {label})"
    return f"? framework ({label})"


def no_caller_phrase(kind, label):
    """one reason as a sentence fragment, for impact's `next:` and --delete and path's note"""
    if kind == 'entry': return ax_edges.entry_phrase(label) + (' (a framework or runner calls it)' if label != 'test' else '')
    if kind == 'test': return 'a test (a runner calls it)'
    if kind == 'registered': return f'registered by {label}: whoever writes that key reaches it, no call site does'
    if kind == 'framework': return f'decorated {label}, which a framework reads: it may call it with no call site here'
    if kind == 'overrides': return (f'it overrides {label}' if label else 'it overrides a library method') + ', so that library calls it'
    if kind == 'base': return f'its type extends {label}, which the graph does not contain: if it overrides one of its methods, that library calls it'
    if kind == 'type decoration': return f'{label}: a framework may enter it through its type'
    if kind == 'by name': return f'{label} call site(s) write its name on a receiver the engine could not type (0 resolved)'
    return label


def _bean_call(q, ids, sites):
    """The container-bean layer on `calls it`, and the only rules in `direct` that a bundle without a container
    never exercises — which is why a container-free JSON library (0 rows in ext_bean_def) was clean on it and a large
    container-wired Java server (213) was not.

        bean_call(q,c,m) :- target(q,"method",m,_), owner(m,ot), bean(_,ot,_), calls(c,m,t,_,_), t != "multi_inferred", t != "stub"

    Whether the container's proxy is on the path decides whether a behavioural annotation added to the method — a
    transaction, a cache, a retry, an authorization check — reaches this caller at all. A call from inside the bean
    goes through `this` and never through the proxy. Returns the callers the plain `calls it` rule must skip, and
    the reason each one gets instead.
    """
    if not (_has(q, 'ext_bean_def') and _has(q, 'ext_inject_point')): return set(), {}
    memb, owner_disp, _tfile, tid_of, _by_tid = _members(q)

    def type_of(sid):
        """owner(x, t) — the type id the symbol's owner display resolves to."""
        r = q("SELECT owner FROM symbols WHERE id=?", sid)
        d = owner_disp(r[0][0]) if r and r[0][0] else None
        return tid_of.get(d) if d else None

    ots = {t for t in (type_of(i) for i in ids) if t}
    beans = {r[0] for r in q("SELECT c1 FROM ext_bean_def")}
    ot = next((t for t in ots if t in beans), None)
    if ot is None: return set(), {}
    # receives_bean(t, into): the type the container hands the bean to — a field injection names the type (c3), a
    # constructor or setter names the method (c4) and the type is that method's owner.
    #   receives_bean(t,into) :- injected(t,into,_), typ(into,_,_)
    #   receives_bean(t,into) :- injected(t,x,_), owner(x,into)
    istype = {r[0] for r in q("SELECT id FROM symbols WHERE type_id IS NOT NULL AND method_id IS NULL")}
    recv = set()
    for t, tgt in q("""SELECT i.c2, COALESCE(s.id, o.id) FROM ext_inject_point i
                            LEFT JOIN symbols s ON s.method_id = i.c4
                            LEFT JOIN symbols o ON o.type_id = i.c3 AND o.method_id IS NULL
                       WHERE i.c2 <> '' AND COALESCE(s.id, o.id) IS NOT NULL"""):
        if t != ot: continue
        recv.add(tgt if tgt in istype else type_of(tgt))
    # …and a point the engine wired to this bean whatever type it declares: an interface-typed @Autowired field or
    # constructor parameter receives the bean too (#1384)
    #   receives_bean(t,into) :- injected_bean(t,into), typ(into,_,_)   ;   injected_bean(t,x), owner(x,into)
    for t, tgt in bean_injections(q):
        if t == ot: recv.add(tgt if tgt in istype else type_of(tgt))
    # a bean call site, any tier but the set, a stub and an event: the event system invokes a listener on the container's
    # bean, so the proxy IS on that path and "an instance it obtained itself" would be false (#1391)
    callers = {c for c, tier, _f, _l in sites if tier not in ('multi_inferred', 'event_dispatch', ax_edges.STUB_TIER)}
    why = {}
    for c in callers:
        cot = type_of(c)
        if cot == ot:
            why[c] = ('calls it from inside the same bean — through this, not through the container proxy, so an '
                      'added proxied annotation does NOT apply to this caller')
        elif cot in recv:
            why[c] = ('calls it on the injected bean — the container proxy is on the path, so an added proxied '
                      'annotation applies here')
        else:
            why[c] = ('calls it on an instance it obtained itself, not from the container — no proxy on the path, '
                      'so an added proxied annotation does not apply here')
    return callers, why


STUB_BYNAME_WHY = 'stubs a method of this name on a mock (receiver not typed): the real method does not run there'


def direct_for_method(q, ids, code=None, rel=None, at=None, lines=None, via=None):
    """direct(q,c,role,why,cert,f,l) for a method target — the rows the answer groups by *why* and *how sure*.

      calls it                                         resolved      a resolved edge
      calls it                                         one of a set  a multi_inferred edge: one member of a set
      handed over as a value                           registered    the engine recorded a hand-off, not a call site
      calls it, one of a candidate set too large …     capped set    the fan-out was truncated; this is a sample
      calls a method of this name (receiver not typed) by name       an unresolved site naming it (not a ctor)
      a sibling of the same type / same file           alongside     no call, no reference: only that a fix touching
                                                                     one often touches the other. Never a seed.
    """
    ph = ','.join('?' * len(ids))
    rows = []
    # ordered by site line: when a caller has several call sites the answer names one of them, and the rules name
    # the lowest. Leaving the order to the table printed a different site (254 against 257) for the same caller.
    # a site inside a mock's stub or verification carries the tier "stub", exactly as the rules' `calls` fact does
    stubs = ax_edges.stub_sites(lambda s_, p_: q(s_, *p_))
    # a chained route link's edge sits on the line of its own verb and path, as in the `calls` fact
    link_line = ax_registration.route_site_lines(q, rel)
    raw = [(c, m, ax_edges.STUB_TIER if sid in stubs else t, f, link_line.get(sid, l)) for sid, c, m, t, f, l in q(
                  f"""SELECT e.call_site_id, e.caller_id, e.callee_method_id, e.tier, s.file_path, s.start_line
                  FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                  WHERE e.callee_method_id IN ({ph}) AND e.callee_provenance='client'
                  ORDER BY s.start_line""", *ids)]
    if link_line: raw.sort(key=lambda r: r[4] or 0)
    sites = [(c, t, f, l) for c, _m, t, f, l in raw]
    bean_callers, why_of = _bean_call(q, ids, sites)
    # a call written against a base this declaration is override-equivalent to (#1542): its row replaces the plain one
    #   direct(q,c,"uses",why,cert,f,l) :- target(q,"method",m,_), via_base(c,m,why,cert,f,l), c != m
    via, via_sites = via if via is not None else via_base_rows(q, lines, stubs, set(ids))
    routes = {(f, l): w for _d, f, l, k, _key, w in ax_registration.registrations(q, rel) if k == 'route'}
    for c, m, tier, f, l in raw:
        # `!via_site(c, m, f, l)` on the plain call rules: the via_base row below says it instead
        if tier != ax_edges.STUB_TIER and (c, m, f or '', l or 0) in via_sites: continue
        cert = ax_edges.direct_cert(tier)
        if tier == ax_edges.STUB_TIER:
            rows.append((c, 'uses', ax_edges.DIRECT_WHY[cert], cert, f or '', l or 0))
        elif tier == 'multi_inferred':
            # rule 208 carries no `!bean_call` guard, so a multi_inferred site stays `one of a set` even into a bean
            rows.append((c, 'uses', 'calls it', 'one of a set', f or '', l or 0))
        elif c not in bean_callers:                                          # `… , !bean_call(q, c, m)`
            # a resolved call AT a route registration is reported as the route (`!route_site` in the rules): the
            # edge is the engine's, the sentence is the registration's. A registration the ROUTE rules named keeps
            # their sentence whatever the tier — it is a more specific true thing than either default.
            why = routes.get((rel(f) if rel and f else f, l))
            if why is None: why = ax_edges.direct_why(tier)
            rows.append((c, 'uses', why, cert, f or '', l or 0))
    # …and for a caller into a container-managed bean, EVERY site of it — the three bean rules end in a bare
    # `calls(c, m, _, f, l)` with no tier test, so a multi_inferred site of a bean caller is a row here too.
    for c, tier, f, l in sites:
        if c in bean_callers and tier != ax_edges.STUB_TIER: rows.append((c, 'uses', why_of[c], 'resolved', f or '', l or 0))
    idset = set(ids)
    rows += [(c, 'uses', why, cert, f, l) for c, m, why, cert, f, l, _e in via if m in idset and c not in idset]
    names = {r[0] for r in q(f"SELECT name FROM symbols WHERE id IN ({ph})", *ids) if r[0]}
    seen = {r[0] for r in rows}
    libsites = ax_edges.library_receiver_sites(lambda s_, p_: q(s_, *p_))           # the kind "library" in the rules
    for n in names:
        for sid, c, f, l, kind in q("""SELECT s.id, s.caller_id, s.file_path, s.start_line, s.kind FROM call_sites s
                                  JOIN unresolved_sites u ON u.call_site_id=s.id WHERE s.callee_name=?""", n):
            if kind in ('new', 'anon_new', 'CONSTRUCTOR_CALL'): continue      # !ctor_kind(k)
            if c in ids: continue                                            # !is_target_decl(q, c)
            rows.append((c, 'uses', STUB_BYNAME_WHY if sid in stubs else ax_edges.LIBRARY_BYNAME_WHY if sid in libsites
                         else 'calls a method of this name (receiver not typed)', 'by name', f or '', l or 0))
    # the declaration handed over as a VALUE — a route registration, a callback — which has no call site at all
    # (the valueref / registered rules). The convention table is shared with the rules, in ax_registration.py, so
    # the two backends cannot disagree about what a registration is.
    if at is not None:
        rows += ax_registration.value_ref_rows(q, names, set(ids), rel, at, lines)
    # a method that DEFINES a bean: whoever the container injects the type it returns into (rule 189)
    rows += _bean_definition_consumers(q, ids)
    # a barrel that re-exports it, or the whole module it is declared in (rules 396 and 399)
    rows += reexport_rows(q, names, code, rel or (lambda x: x),
                          {f for (f,) in q(f"SELECT file FROM symbols WHERE id IN ({ph}) AND file IS NOT NULL", *ids)},
                          lines)
    # alongside: siblings of the target's own type, then the other types declared in the same file
    owners = {r[0] for r in q(f"SELECT owner FROM symbols WHERE id IN ({ph})", *ids) if r[0]}
    memb, owner_disp, tfile, _tid, _by_tid = _members(q)
    owners = {owner_disp(o) or o for o in owners}          # target_owner(q,t) :- target(q,"method",m,_), owner(m,t)
    for o in owners:
        for c in memb.get(o, ()):
            # a caller can ALSO be a sibling: the rules have no "already reported" guard, so both rows exist and
            # the answer groups the same callable under `calls it` and under `alongside`.
            if c not in ids:
                rows.append((c, 'uses', 'a sibling of the same type', 'alongside', '', 0))
    # …and the callables of the OTHER types declared in the same file as the target's owner:
    #   alongside(q,c,"declared in the same file") :- target_owner(q,t), type_in_file(t,f), type_in_file(t2,f),
    #                                                t2 != t, callable_member(t2,c)
    # On JsonNode that is the nested OverwriteMode enum — three rows the sibling rule alone does not reach.
    # shares_field: a sibling that references the SAME field of the owner as the target does. Soufflé words those
    #   "a sibling of the same type, using the same field X"
    # and the plain ones "a sibling of the same type" — the ids are the same either way, only the wording differs,
    # which is why an id-only comparison called this exact when it was not.
    #   target_field(q,n) :- is_target_decl(q,m), ref(m,n,_,ek,_,_), !local_kind(ek), target_owner(q,t),
    #                        member(t,_,n,k), (k="field" ; k="const")
    #   shares_field(q,c,n) :- target_field(q,n), ref(c,n,_,ek,_,_), !local_kind(ek), callable_member(t,c)
    # `refs` carries (name, file, line) with no owning callable, so each ref is attributed to the innermost
    # callable whose line span contains it — the same span walk `defines` uses.
    fields = set()
    for o in owners:
        for (n, k) in q("SELECT name, kind FROM symbols WHERE owner=? AND kind IN ('field','const','enum_member')", o):
            if n: fields.add(n)
    if fields:
        # every file a MEMBER of the owner is written in, not just the file of the owner's own type symbol.
        # `member(t,c,…)` resolves the owner display to one type id, so a type owns every method written with
        # that display wherever it lives: a large Java server has two storage adapters sharing one display, and taking the
        # first type symbol's file left 179 rows worded "a sibling of the same type" where the rules say
        # "…, using the same field cached".
        want_files = set()
        for (f,) in q(f"SELECT file FROM symbols WHERE id IN ({ph}) AND file IS NOT NULL", *ids): want_files.add(f)
        for o in owners:
            for (f,) in q("SELECT file FROM symbols WHERE display=? AND type_id IS NOT NULL AND file IS NOT NULL", o):
                want_files.add(f)
            for c in memb.get(o, ()):
                r = q("SELECT file FROM symbols WHERE id=? AND file IS NOT NULL", c)
                if r: want_files.add(r[0][0])
        spans = {}
        for f in sorted(want_files):
            spans.setdefault(f, [])
            for cid, ln, en in q("""SELECT id, line, end_line FROM symbols WHERE file=? AND method_id IS NOT NULL
                                    AND line IS NOT NULL AND end_line IS NOT NULL""", f):
                spans[f].append((ln, en, cid))
        tgt_fields, by_caller = set(), {}
        for f, sp in spans.items():
            sp.sort(key=lambda x: (x[0], -x[1]))
            # `!local_kind(ek)`: a LOCAL_VARIABLE / PARAMETER / LAMBDA_PARAMETER reference that happens to share a
            # field's name is not a use of the field. Ignoring the entity kind made every sibling declaring a local
            # of that name look like it shared the field, so they were reported as
            # "…, using the same field X" where the rules say plainly "a sibling of the same type".
            for name, rf, rl, ek in q("""SELECT name, file, line, entity_kind FROM refs
                                         WHERE file=? AND name IS NOT NULL""", f):
                if ek in LOCAL_KINDS: continue
                if name not in fields: continue
                inner = None
                for ln, en, cid in sp:
                    if ln <= (rl or 0) <= en: inner = cid
                if inner is None: continue
                if inner in ids: tgt_fields.add(name)
                by_caller.setdefault(inner, set()).add(name)
        # ONE ROW PER SHARED FIELD: `shares_field(q,c,n)` is keyed on the field, so a sibling that references three
        # of the target's fields is three rows, each naming one — and rule 329 only emits the plain
        # "a sibling of the same type" for siblings that share NONE. Collapsing them to a single row naming the
        # first field gave 40 rows where the rules give 80, and it only shows on a type with more than one field,
        # which is why six hand-picked fixtures did not catch it.
        expanded = []
        for r in rows:
            if r[3] != 'alongside' or r[2] != 'a sibling of the same type':
                expanded.append(r); continue
            shared = sorted(by_caller.get(r[0], set()) & tgt_fields)
            if shared:
                for n in shared:
                    expanded.append((r[0], r[1], f'a sibling of the same type, using the same field {n}', r[3], r[4], r[5]))
            else:
                expanded.append(r)
        rows = expanded
    # only the ALONGSIDE rows emitted so far — building this from every row folds in the resolved callers, and a
    # caller that also lives in the target's file then never gets its `declared in the same file` row.
    sib = {r[0] for r in rows if r[3] == 'alongside'}
    for o in owners:
        # `symbols.owner` is a DISPLAY name, not an id — looking the owning type up by id silently found nothing.
        # `type_in_file(t2, f)` resolves t2 through the same {display: type_id} map, first id wins — so a member
        # whose owner DISPLAY is ambiguous belongs to whichever file that first id sits in, not to the file the
        # member is written in. This bundle has six classes called `Config`; matching by file alone attributed
        # seven members of one of them to a nested class in another.
        # target_owner(q,t) is a type ID; type_in_file(t,f) is THAT symbol's file
        t_own = _tid.get(o)
        for (f,) in (q("SELECT file FROM symbols WHERE id=? AND file IS NOT NULL", t_own) if t_own else []):
            for c, _t2 in _same_file_members(q, t_own, f):
                # same as the sibling rule: a CALLER can also be declared in the same file, and rule 330 has no
                # "already reported" guard — only `t2 != t`. Excluding callers here dropped the one row that kept
                # this bundle from parity (LDAPOperationManager.<anon LdapOperation>.execute, which calls the
                # target AND lives in its file).
                if c not in ids and c not in sib:
                    rows.append((c, 'uses', 'declared in the same file', 'alongside', '', 0)); sib.add(c)
    # DEDUPED: a Datalog relation is a set. Duplicate rows here inflate the per-caller site count the formatter
    # sorts on and caps by, so the same answer prints a different subset — 35 rows for 31 distinct ones was enough
    # to change which callers appeared at all.
    seen_row = set(); uniq = []
    for r in rows:
        if r not in seen_row: seen_row.add(r); uniq.append(r)
    return uniq


_MEM_IDX = {}
def _members(q):
    """`member(t,c,_,k)` for the callables, keyed by the type DISPLAY the owner resolves to, plus that resolver
    and each type's file.

    `symbols.owner` is a display and does not have to name a type: a method on an enum constant body is owned by
    `MyEnum2457Base.B`, which has no type row at all. The exporter walks the display up until a type answers
    (`owner_tid`), so `B.foo` is a member of `MyEnum2457Base`. Matching `owner = ?` exactly instead dropped every
    such method — three `alongside` rows on EnumAsMapKeySerializationTest, where each enum constant overrides
    `foo`, and `B.foo` was not even recognised as a sibling of its own enum.
    """
    key = id(q)
    if key not in _MEM_IDX:
        # tid_of: display -> type id, FIRST id wins, exactly as the exporter builds it
        tfile, tid_of = {}, {}
        for disp, f, t in q("SELECT display, file, type_id FROM symbols WHERE type_id IS NOT NULL"):
            tfile.setdefault(disp, f); tid_of.setdefault(disp, t)
        up = {}
        def owner_disp(d):
            """the display of the nearest enclosing type, or None — `owner_tid` without the last lookup."""
            if d in up: return up[d]
            o = d
            while o and o not in tfile: o = o.rsplit('.', 1)[0] if '.' in o else ''
            up[d] = o or None
            return up[d]
        idx, by_tid = {}, {}
        # table order, so a sibling list comes out in the same order the old `WHERE owner = ?` gave it
        for i, o, n, k in q("SELECT id, owner, name, kind FROM symbols WHERE method_id IS NOT NULL AND owner IS NOT NULL"):
            t = owner_disp(o)
            if t:
                idx.setdefault(t, []).append(i)
                if t in tid_of: by_tid.setdefault(tid_of[t], []).append((i, n, k))
        # FIELDS are members too — `declares(t,n) :- member(t,_,n,_)` is how a subclass shadows an inherited name.
        # The exporter keys a field on `tid_of[f.owner]` with NO walk-up (unlike a method), falling back to the
        # file's module node, so this reproduces that exactly rather than reusing owner_disp.
        mod_of = {}
        for i, f in q("SELECT id, file FROM symbols WHERE kind='module' AND file IS NOT NULL"):
            mod_of.setdefault(f, i)
        for rid, fid, o, n, k, f in q("""SELECT rowid, id, owner, name, kind, file FROM symbols
                                         WHERE method_id IS NULL AND type_id IS NULL
                                         AND kind IN ('field','const','enum_member','variable')"""):
            t = tid_of.get(o or '') or mod_of.get(f or '')
            if t: by_tid.setdefault(t, []).append((fid or f"f:{rid}", n, k))
        _MEM_IDX[key] = (idx, owner_disp, tfile, tid_of, by_tid)
    return _MEM_IDX[key]


_OWNER_FILE = {}
def _owner_file(q, disp):
    """the file of the type a DISPLAY resolves to — first id wins, as the exporter's tid_of does."""
    if disp not in _OWNER_FILE:
        r = q("SELECT file FROM symbols WHERE display=? AND type_id IS NOT NULL LIMIT 1", disp)
        _OWNER_FILE[disp] = r[0][0] if r else None
    return _OWNER_FILE[disp]


_INJECTED = {}
def _injected(q):
    """`injected(t,into,kind)` — the exporter's own query, verbatim.

    c4 is the method that receives the value and is '-' for a FIELD injection, the case with no call site at all;
    a field injection is attributed to the type that declares it (c3). An inner join here drops about half of
    every project's injection points, which is why both legs are LEFT.
    """
    key = id(q)
    if key not in _INJECTED:
        idx = {}
        if _has(q, 'ext_inject_point'):
            for t, into, kind in q("""SELECT i.c2, COALESCE(s.id, o.id), i.c0 FROM ext_inject_point i
                                           LEFT JOIN symbols s ON s.method_id = i.c4
                                           LEFT JOIN symbols o ON o.type_id = i.c3 AND o.method_id IS NULL
                                      WHERE i.c2 <> '' AND COALESCE(s.id, o.id) IS NOT NULL"""):
                idx.setdefault(t, set()).add((into, kind or 'injected'))
        _INJECTED[key] = idx
    return _INJECTED[key]



_REGISTERS = {}
def _registers(q):
    """`registers(t,by,kind)`: a bean of type t whose definition site is an annotation declared on ANOTHER type `by`.

    The engine records where each bean comes from (`ext_bean_def.c3`): for @EnableConfigurationProperties({T.class})
    and for a package scan (@MapperScan, @ConfigurationPropertiesScan) that is the annotation on the configuration class,
    and `type_use` names the type that annotation sits on. A stereotype's site is on the bean's own type, so it is not a
    registration by someone else and is left out. One query, read by the exporter (the rules) and by the fast path.
    """
    key = id(q)
    if key not in _REGISTERS:
        idx = {}
        if _has(q, 'ext_bean_def') and _has(q, 'type_use'):
            for t, by, kind in q("""SELECT DISTINCT b.c1, s.id, b.c2 FROM ext_bean_def b
                                         JOIN type_use u ON u.owner_id = b.c3 AND u.owner_kind = 'ANNOTATION'
                                                        AND u.context = 'ANNOTATION_TYPE'
                                         JOIN symbols s ON s.id = u.owner_type_id AND s.method_id IS NULL
                                    WHERE b.c1 IS NOT NULL AND u.owner_type_id <> b.c1"""):
                idx.setdefault(t, set()).add((by, kind or 'bean'))
        _REGISTERS[key] = idx
    return _REGISTERS[key]


_FACTORIES = {}
def _factories(q):
    """`bean_factory(m,t)`: the method an @Bean factory is declared on, and the type it produces."""
    key = id(q)
    if key not in _FACTORIES:
        idx = {}
        if _has(q, 'ext_bean_def'):
            for mid, t in q("SELECT c3, c1 FROM ext_bean_def WHERE c2 = 'factory_method' AND c3 IS NOT NULL AND c3 <> ''"):
                idx.setdefault(mid, set()).add(t)
        _FACTORIES[key] = idx
    return _FACTORIES[key]


def _bean_definition_consumers(q, ids):
    """A method that DEFINES a bean (@Bean): whoever the container injects that type into.

        direct(q,c,"uses",cat("is injected with the bean this defines (",kind,")"),"resolved","",0) :-
            target(q,"method",m,_), bean_factory(m,bt), injected(bt,c,kind), c != m

    There is no call site anywhere on this path — the container is the caller — so nothing else in `direct`
    finds these rows.
    """
    if not (_has(q, 'ext_bean_def') and _has(q, 'ext_inject_point')): return []
    inj = _injected(q)
    # c3 is the METHOD the @Bean factory is declared on. Matching on the method's OWNER being a bean instead
    # (`ext_bean_def.c1`) is every method of every @Service, which is what this used to emit; see impact.dl.
    factory_of = {}
    for mid, t in q("SELECT c3, c1 FROM ext_bean_def WHERE c2 = 'factory_method' AND c3 IS NOT NULL AND c3 <> ''"):
        factory_of.setdefault(mid, set()).add(t)
    if not factory_of: return []
    out = set()
    for m in ids:
        for bt in factory_of.get(m, ()):
            for c, kind in inj.get(bt, ()):
                if c != m:
                    out.add((c, 'uses', f'is injected with the bean this defines ({kind})', 'resolved', '', 0))
    return sorted(out)


def _name_match_contract(q, ids):
    """Rules 166/168, which fire only under `flag("no_overrides")` — a bundle whose engine emits no override rows.

        contract(q,o,"declares the same member in a subtype (…)")   :- owner(m,t), member(t,m,n,_),
                                                                       extends(s,t), member(s,o,n,_), o != m
        contract(q,o,"declares the same member in a supertype (…)") :- owner(m,t), member(t,m,n,_),
                                                                       extends(t,u), member(u,o,n,_), o != m

    Dropping this tier does not merely lose the contract rows: `seed_of(q,c) :- contract(q,c,_)`, so the closure
    loses its seeds with them. On a JS bundle that took one method target from 18 tests reaching the change to 1.
    """
    if not _has(q, 'type_ancestors'): return []
    _idx, owner_disp, _tf, tid_of, by_tid = _members(q)
    ph = ','.join('?' * len(ids))
    tgt = {}
    for i, o, n in q(f"SELECT id, owner, name FROM symbols WHERE id IN ({ph})", *ids):
        d = owner_disp(o) if o else None
        t = tid_of.get(d) if d else None
        if t and n: tgt[i] = (n, t)
    if not tgt: return []
    ts = sorted({t for _n, t in tgt.values()})
    tph = ','.join('?' * len(ts))
    subs, sups = {}, {}
    for s_, t_ in q(f"SELECT type_id, ancestor_type_id FROM type_ancestors WHERE ancestor_type_id IN ({tph})", *ts):
        subs.setdefault(t_, []).append(s_)
    for s_, t_ in q(f"SELECT type_id, ancestor_type_id FROM type_ancestors WHERE type_id IN ({tph})", *ts):
        sups.setdefault(s_, []).append(t_)
    out = []
    for m, (n, t) in tgt.items():
        # `member(t,m,n,_)`: the target has to be a member of that type under that name
        if not any(mm == m for mm, _n, _k in by_tid.get(t, ())): continue
        for rel, why in ((subs, 'declares the same member in a subtype (a name match: this graph has no override table)'),
                         (sups, 'declares the same member in a supertype (a name match: this graph has no override table)')):
            for other in rel.get(t, ()):
                for o, nn, _k in by_tid.get(other, ()):
                    if nn == n and o != m: out.append((o, why))
    return out


def contract_for_method(q, ids):
    """contract(q,c,why) for a method target: `overrides it` / `it overrides this`, the target never itself."""
    ph = ','.join('?' * len(ids))
    out = []
    for (o,) in q(f"SELECT overriding_method_id FROM overrides WHERE method_id IN ({ph})", *ids):
        if o not in ids: out.append((o, 'overrides it'))
    for (b,) in q(f"SELECT method_id FROM overrides WHERE overriding_method_id IN ({ph})", *ids):
        if b not in ids: out.append((b, 'it overrides this'))
    # flag("no_overrides") :- the bundle has no `overrides` rows at all. The types are still there, so a same-named
    # member of a sub- or supertype is bound by the same contract, said as a name match rather than as an override.
    if not q("SELECT 1 FROM overrides LIMIT 1"): out += _name_match_contract(q, ids)
    # the dispatch base the engine records no override row for (#1011): read from dispatch_candidates UNFILTERED,
    # because whether a declaration implements an interface method is not a question about reachability — the rules
    # read `implements_pair`, which is the same table without the closure's RTA filter. A `structural` pair is a
    # shape match nobody declared, so it is not a contract (axiomcode-impact excludes it from implements_pair too).
    if q("SELECT 1 FROM sqlite_master WHERE name='dispatch_candidates'"):
        for (b,) in q(f"""SELECT DISTINCT dc.base_method_id FROM dispatch_candidates dc
                          WHERE dc.candidate_method_id IN ({ph}) AND dc.base_method_id <> dc.candidate_method_id
                            AND dc.basis <> 'structural'
                            AND NOT EXISTS (SELECT 1 FROM overrides o WHERE (o.method_id = dc.base_method_id AND o.overriding_method_id = dc.candidate_method_id)
                                                                         OR (o.overriding_method_id = dc.base_method_id AND o.method_id = dc.candidate_method_id))""", *ids):
            if b not in ids: out.append((b, 'it implements this — the engine records a dispatch candidate here and no override row'))
        # …and asked of the BASE, the implementations it dispatches to: an interface method's own implementers had
        # no row at all where the engine keeps no override table. `value` pairs are excluded as the rules exclude them.
        for (m,) in q(f"""SELECT DISTINCT dc.candidate_method_id FROM dispatch_candidates dc
                          WHERE dc.base_method_id IN ({ph}) AND dc.base_method_id <> dc.candidate_method_id
                            AND dc.basis NOT IN ('structural', 'value')
                            AND NOT EXISTS (SELECT 1 FROM overrides o WHERE (o.method_id = dc.base_method_id AND o.overriding_method_id = dc.candidate_method_id)
                                                                         OR (o.overriding_method_id = dc.base_method_id AND o.method_id = dc.candidate_method_id))""", *ids):
            if m not in ids: out.append((m, 'implements it — the engine records a dispatch candidate here and no override row'))
    return sorted(set(out))                       # a set, for the same reason


def contract_for_param(q, ids):
    """Rules 170/171 — a PARAMETER's contract is the override set, worded as the parameter list it shares.

        contract(q,o,"overrides the method — same parameter list") :- override(m,o), !target(q,_,o,_)
        contract(q,b,"the method overrides this — same parameter list") :- override(b,m)

    Note the asymmetry: only the first leg excludes a target, and reproducing it is the difference between the
    two backends agreeing and not on a method that both overrides and is overridden.
    """
    ph = ','.join('?' * len(ids))
    out = []
    for (o,) in q(f"SELECT overriding_method_id FROM overrides WHERE method_id IN ({ph})", *ids):
        if o not in ids: out.append((o, 'overrides the method — same parameter list'))
    for (b,) in q(f"SELECT method_id FROM overrides WHERE overriding_method_id IN ({ph})", *ids):
        out.append((b, 'the method overrides this — same parameter list'))
    return sorted(set(out))


def direct_for_param(q, ids):
    """Rules 283/284/285 — a PARAMETER of a method: who passes an argument for it.

        direct(q,m,"uses","declares it","resolved","",0)                        :- target(q,"param",m,_)
        direct(q,c,"uses","passes an argument for it","resolved",f,l)           :- calls(c,m,_,f,l)
        direct(q,c,"uses","calls a method of this name (receiver not typed) — its argument list must match",
                                                                "by name",f,l) :- unresolved(c,n,k,f,l), !ctor_kind(k), k != "library"

    Rule 284 takes EVERY call site with no tier test and no `!bean_call` guard: an argument list is a contract the
    container's proxy has nothing to do with, so the bean layer that splits `calls it` three ways is absent here.

    The `alongside` tier is a method target's, exactly — same ids, same `target_owner`, and `is_target_decl` holds
    for both kinds — so it is taken from there rather than reimplemented against the same tables.
    """
    ph = ','.join('?' * len(ids))
    rows = [(m, 'uses', 'declares it', 'resolved', '', 0) for m in ids]
    for c, f, l in q(f"""SELECT e.caller_id, s.file_path, s.start_line
                         FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                         WHERE e.callee_method_id IN ({ph}) AND e.callee_provenance='client'
                         ORDER BY s.start_line""", *ids):
        rows.append((c, 'uses', 'passes an argument for it', 'resolved', f or '', l or 0))
    names = {r[0] for r in q(f"SELECT name FROM symbols WHERE id IN ({ph})", *ids) if r[0]}
    libsites = ax_edges.library_receiver_sites(lambda s_, p_: q(s_, *p_))
    for n in sorted(names):
        for sid, c, f, l, kind in q("""SELECT s.id, s.caller_id, s.file_path, s.start_line, s.kind FROM call_sites s
                                  JOIN unresolved_sites u ON u.call_site_id=s.id WHERE s.callee_name=?""", n):
            if kind in CTOR_KINDS or sid in libsites: continue           # !ctor_kind(k), k != "library"
            rows.append((c, 'uses', 'calls a method of this name (receiver not typed) — its argument list must '
                                    'match', 'by name', f or '', l or 0))
    rows += [r for r in direct_for_method(q, ids) if r[3] == 'alongside']
    return rows


def direct_for_var(q, ids, name, at, rel, edges):
    """Rules 294/295 — a LOCAL as the target: the closures declared inside the method that capture it.

        direct(q,m,"uses","declares it","resolved","",0)                              :- target(q,"var",m,_)
        direct(q,c,"uses","captures it (defined inside the method)","resolved",f,l)
                                     :- target(q,"var",m,x), edge(m,c,"defines"), ref(c,x,_,ek,f,l), local_kind(ek)

    A local is not the method: seeding the method would answer a signature change instead. Only the closures
    declared inside it carry the value out, which is why rule 366 seeds THEM and not `m`.
    """
    rows = [(m, 'uses', 'declares it', 'resolved', '', 0) for m in ids]
    inner = {b for a, b, t in edges if t == 'defines' and a in ids}
    if inner and name:
        for f, l, ek in q("""SELECT file, line, entity_kind FROM refs WHERE name=? AND line > 0""", name):
            if (ek or '') not in LOCAL_KINDS: continue
            c = at(f, l)
            if c in inner:
                rows.append((c, 'uses', 'captures it (defined inside the method)', 'resolved',
                             rel(f) if f else '', l or 0))
    rows += [r for r in direct_for_method(q, ids) if r[3] == 'alongside']
    return sorted(set(rows)), inner

# ── solve: the dict `Impact.run()` returns, without the .facts round trip ─────────────────────────────────────

SOLVE_KINDS = {'method', 'type', 'field', 'decoration', 'string', 'config', 'newconst',
               'param', 'var', 'clinit', 'typeparam'}        # every kind the skill can resolve


def _ckey(k):
    """the canonical form of a configuration key: a framework binds app.serverPrefix, app.server-prefix,
    app.server_prefix and APP_SERVER_PREFIX to the same property, so every spelling collapses to one."""
    return re.sub(r'[^a-z0-9.]', '', (k or '').lower())


_DEC_LITS = {}
def _dec_literals(q, at):
    """`dec_literal(c,d,v,f,l)` — the strings written INSIDE a decoration.

    @Listener(topics = "topicOne"), @RequestMapping("/a/{b}"), @Value("${app.prefix}"). `literals` does not carry
    these at all, and they are how a topic, a queue, a route, a bean qualifier or a configuration key binds.
    """
    key = id(q)
    if key not in _DEC_LITS:
        rows = []
        for oid, name, text, f, l in (q("SELECT owner_id, name, text, file, line FROM decorations "
                                        "WHERE text IS NOT NULL AND text <> ''") if _has(q, 'decorations') else []):
            c = at(f, l) or oid
            if not c: continue
            for v in set(re.findall(r'"{1,3}([^"]{1,120})"{1,3}', text or '')):
                rows.append((c, (name or '').split('.')[-1], v, f or '', l or 0))
        _DEC_LITS[key] = sorted(set(rows))
    return _DEC_LITS[key]


def direct_for_config(q, keys, at, rel):
    """Rules 181/183 — a CONFIGURATION KEY as the target.

        direct(q,m,"reads",cat("reads this configuration key (",why,")"),"resolved","",0) :- config(k,m,why)
        direct(q,c,"produces",cat("BINDS the key here, at the @",dn," placeholder — …"),"resolved",f,l)
                                                                                   :- config_site(k,c,dn,f,l)

    No call reaches a method the container binds a key into, so nothing else in `direct` finds these. The binding
    site is the one line that ties the key to the code, and the one a rename has to change with it.
    Returns (rows, readers) — the readers are seeded by rule 371 directly, not only through the generic rule.
    """
    rows, readers = [], set()
    if _has(q, 'ext_config_affects_method'):
        for k, m, why in q("SELECT a.c0, a.c1, a.c2 FROM ext_config_affects_method a "
                           "JOIN symbols s ON s.method_id = a.c1"):
            if _ckey(k) not in keys: continue
            readers.add(m)
            rows.append((m, 'reads', f"reads this configuration key ({why or 'bound'})", 'resolved', '', 0))
    # config_site(k,c,dn,f,l) :- dec_literal(c,dn,v,f,l), the ${…} placeholders written in v — or v itself when it
    # is already a dotted key. Matched on the canonical key, so the spelling at the site need not be the one asked.
    for c, dn, v, f, l in _dec_literals(q, at):
        found = re.findall(r'\$\{\s*([A-Za-z0-9_.\-]+)\s*(?::[^}]*)?\}', v)
        if not found and re.fullmatch(r'[A-Za-z0-9_.\-]+\.[A-Za-z0-9_.\-]+', v): found = [v]
        for k in found:
            if _ckey(k) in keys:
                rows.append((c, 'produces', f"BINDS the key here, at the @{dn} placeholder — this is the line a "
                                            f"rename must change", 'resolved', rel(f) if f else '', l or 0))
    return sorted(set(rows)), readers


def direct_for_decoration(q, ids):
    """Rule 336 — an ANNOTATION as the target: the declarations that carry it.

        direct(q,c,"uses","carries this decoration","resolved","",0) :- target(q,"decoration",c,_)

    The target ids ARE the carriers (the skill resolves `@Name` to them), so there is nothing to join. What the
    framework DOES with the annotation is not in the graph, and no rule pretends otherwise.
    """
    return [(c, 'uses', 'carries this decoration', 'resolved', '', 0) for c in ids]


def direct_for_string(q, vals, at, rel):
    """Rules 401/402 — a STRING as the target: a topic, a queue, a route, a bean qualifier.

        direct(q,c,"uses","names it in a string literal","text",f,l)      :- literal(c,v,f,l)
        direct(q,c,"uses",cat("binds to it through @",d),"text",f,l)      :- dec_literal(c,d,v,f,l)

    A name in a namespace that is not the code's: the compiler is silent about it and a rename breaks it at run
    time. `literal` is the exporter's filtered view of `literals` — an identifier-shaped value under 64 chars —
    and `dec_literal` is the strings written INSIDE a decoration, which `literals` does not carry at all.
    """
    rows = []
    if _has(q, 'literals'):
        # strings only: the v8 index also carries numbers and booleans, and `True` is identifier-shaped
        try: lit_rows = q("SELECT value, file, line FROM literals WHERE value GLOB '[A-Za-z_]*' AND length(value) < 64 AND kind = 'string'")
        except Exception: lit_rows = q("SELECT value, file, line FROM literals WHERE value GLOB '[A-Za-z_]*' AND length(value) < 64")
        for v, f, l in lit_rows:
            if v not in vals or not re.fullmatch(r'[A-Za-z_]\w*', v): continue
            c = at(f, l)
            if c: rows.append((c, 'uses', 'names it in a string literal', 'text', rel(f) if f else '', l or 0))
    for c, d, v, f, l in _dec_literals(q, at):
        if v in vals:
            rows.append((c, 'uses', f"binds to it through @{d}", 'text', rel(f) if f else '', l or 0))
    return sorted(set(rows))
BASE_REF_SQL = ("SELECT name, line FROM type_refs WHERE file=? AND context IN "
                "('BASE_CLASS','SUPER_TYPE','IMPLEMENTS_INTERFACE','EXTENDS_TYPE')")
# ── the generated-member layer: `gen`, and the eight rules that read it ───────────────────────────────────────
# What a decoration or a shape GENERATES is not in any table — no accessor it creates has a declaration, and no
# call into one has an edge. The rules stand in for the compiler here, and this was the last thing the SQL path
# could not derive, so a record, a Lombok-style type or a base class named in the convention table declined.
GENERATED = {'Data': {'get', 'set', 'is', 'ctor'}, 'Getter': {'get', 'is'}, 'Setter': {'set'},
             'Value': {'get', 'is', 'ctor'}, 'Builder': {'builder'}, 'AllArgsConstructor': {'ctor'},
             'RequiredArgsConstructor': {'ctor'}, 'With': {'with'}, 'Accessors': {'fluent'},
             'dataclass': {'ctor'}, 'attrs': {'ctor'}, 'define': {'ctor'}, 'BaseModel': {'ctor'},
             # A BASE CLASS that generates a constructor from the annotated members, exactly as BaseModel does.
             # `class Point(NamedTuple): zip_code: str` gets __new__ taking every member positionally, so a
             # retype breaks each construction site at the argument it passes -- the Lombok @AllArgsConstructor
             # shape, in Python. Without the entry no generated-members line fires and the retype warning that
             # names the constructor stays silent, which is the one line that led to the real break when it did.
             # TypedDict generates no callable, but its members are reached by STRING KEY (`d["zip_code"]`), so
             # naming it here is what makes the [text] layer's string hits legible as members rather than noise.
             'NamedTuple': {'ctor'}, 'TypedDict': {'ctor'},
             # discriminating names only. The ORM's 2.0 API states its base outright; 1.x builds one with
             # declarative_base(), which the base-alias rule in impact.dl resolves through. Django's
             # `models.Model` is NOT here: the parser keeps only the last segment, so the key would be
             # `Model` and would fire on any project's own class of that name.
             'DeclarativeBase': {'ctor'}, 'declarative_base': {'ctor'}, 'SQLModel': {'ctor'},
             'BaseSettings': {'ctor'}, 'Struct': {'ctor'}}

_SYM_VIEW = {}
def _sym_view(q):
    """`g.sym` — {id: row} over the symbols carrying a method or a type, ONE row per id (the LAST), in table
    order. Several relations are built by walking it in that order and stopping at the first match, so a dict
    built any other way is not the same walk."""
    key = id(q)
    if key not in _SYM_VIEW:
        one = {}
        for i, nm, f, ln, en, kind, tid in q("""SELECT id, name, file, line, end_line, kind, type_id FROM symbols
                                                WHERE method_id IS NOT NULL OR type_id IS NOT NULL"""):
            one[i] = (nm, f, ln, en, kind, tid)
        _SYM_VIEW[key] = one
    return _SYM_VIEW[key]


_DECORATED = {}
def _decorated(q):
    """`decorated(s,d)` — the short name of every decoration on a symbol, field or type alike."""
    key = id(q)
    if key not in _DECORATED:
        out = {}
        for oid, nm in (q("SELECT owner_id, name FROM decorations") if _has(q, 'decorations') else []):
            if oid: out.setdefault(oid, set()).add((nm or '').split('.')[-1])
        _DECORATED[key] = out
    return _DECORATED[key]


_GEN_TABLE = {}
def gen_table(q, code):
    """`gen_table(d,w)` — what decoration d generates, plus a project's OWN decorator that wraps a generating one
    (`def frozen(cls): return dataclass(frozen=True)(cls)`): if the declaration's own source names a generator, it
    generates the same members. First declaration of that name wins, matched or not, as the exporter has it."""
    key = id(q)
    if key in _GEN_TABLE: return _GEN_TABLE[key]
    tbl = {d: set(ws) for d, ws in GENERATED.items()}
    used = {(nm or '').split('.')[-1] for (nm,) in q("SELECT name FROM decorations")} if _has(q, 'decorations') else set()
    if used - set(tbl):
        sym = _sym_view(q)
        for d in sorted(used - set(tbl)):
            for _i, (nm, f, ln, en, _k, _t) in sym.items():
                if nm != d or not f or not ln: continue
                body = '\n'.join(code(f)[ln - 1:(en or ln) + 1])
                hit = {w for k, ws in GENERATED.items() if re.search(rf'\b{re.escape(k)}\b', body) for w in ws}
                if hit: tbl[d] = hit
                break
    # a base class built by a factory (`Base = declarative_base()`): the written name discriminates nothing and
    # an assignment has no body for the alias rule, so bind the name from the assignment itself. Mirrors the same
    # scan in axiomcode-impact -- the rules and this fast path must not disagree about what generates members.
    if _has(q, 'type_refs'):
        bases = {r[0] for r in q("SELECT DISTINCT name FROM type_refs WHERE context IN "
                                 "('BASE_CLASS','SUPER_TYPE','EXTENDS_TYPE')")}
        for b in sorted(bases - set(tbl)):
            if not b or not re.fullmatch(r'\w+', b):
                continue
            pat = re.compile(rf'^\s*{re.escape(b)}\s*(?::[^=]+)?=\s*(\w+)\s*\(')
            for (fl,) in q("SELECT DISTINCT file FROM type_refs WHERE name = ? AND file IS NOT NULL", b):
                for ln in (code(fl) or []):
                    m = pat.match(ln)
                    if m and m.group(1) in GENERATED:
                        tbl[b] = set(GENERATED[m.group(1)]); break
                if b in tbl: break
    return _GEN_TABLE.setdefault(key, tbl)


_GEN_ALIAS = {}
def _gen_alias(q, code):
    """`gen_alias(d,w) :- named(d,m), ref(m,g,…), gen_table(g,w), d != g`.

    `named(d,m)` is METHODS only — an annotation TYPE of that name declares nothing here and cannot be an alias.
    Matching any symbol treated two annotations that generate nothing as generators.
    """
    key = id(q)
    if key in _GEN_ALIAS: return _GEN_ALIAS[key]
    tbl = gen_table(q, code)
    out = {}
    used = {(nm or '').split('.')[-1] for (nm,) in q("SELECT name FROM decorations")} if _has(q, 'decorations') else set()
    if used and _has(q, 'refs'):
        for d in sorted(used):
            for m, mf, ml, me in q("""SELECT id, file, line, end_line FROM symbols
                                      WHERE name=? AND method_id IS NOT NULL AND kind<>'module'
                                        AND file IS NOT NULL AND line > 0""", d):
                for (g,) in q("SELECT name FROM refs WHERE file=? AND line BETWEEN ? AND ?", mf, ml, me or ml):
                    if g in tbl and g != d: out.setdefault(d, set()).update(tbl[g])
    return _GEN_ALIAS.setdefault(key, out)


_TYPE_SPANS = {}
def _type_at(q, f, line):
    """`type_at(f,l)` — the innermost TYPE whose span contains the line, the exporter's own walk."""
    key = id(q)
    if key not in _TYPE_SPANS:
        idx = {}
        for i, (_nm, ff, ln, en, _k, tid) in _sym_view(q).items():
            if tid and ff and ln and en: idx.setdefault(ff, []).append((ln, en, i))
        for v in idx.values(): v.sort()
        _TYPE_SPANS[key] = idx
    best = None
    for a, b, i in _TYPE_SPANS[key].get(f, ()):
        if a <= line <= b and (best is None or (b - a) < best[0]): best = (b - a, i)
    return best[1] if best else None


_BASE_NAME = {}
def _base_name(q):
    """`base_name(t,n)` — the supertype as WRITTEN. A library base the engine never resolved is still a generator
    when the convention table names it, and only the written name can see that. Java records no line for one, and
    then it belongs to every type declared in that file."""
    key = id(q)
    if key in _BASE_NAME: return _BASE_NAME[key]
    out = {}
    if _has(q, 'type_refs'):
        for nm, f, ln in q("""SELECT name, file, line FROM type_refs
                              WHERE context IN ('BASE_CLASS','SUPER_TYPE','IMPLEMENTS_INTERFACE','EXTENDS_TYPE')"""):
            short = (nm or '').split('.')[-1]
            if ln and ln > 0:
                t = _type_at(q, f, ln)
                if t: out.setdefault(t, set()).add(short)
            elif not ln:
                for (x,) in q("SELECT id FROM symbols WHERE file = ? AND type_id IS NOT NULL", f):
                    out.setdefault(x, set()).add(short)
    return _BASE_NAME.setdefault(key, out)


def gen_of(q, tids, code):
    """`gen(t,w)` and `gen_source(t,d,why)` for the given types — seven legs, in rule order.

        gen(t,w) :- decorated(t,d), gen_table(d,w)                              a decoration on the type
        gen(t,w) :- extends(t,u), decorated(u,d), gen_table(d,w)                …or on a base class
        gen(t,w) :- field(fl,t,…), decorated(fl,d), gen_table(d,w)              …or on one of its fields
        gen(t,w) :- base_name(t,n), gen_table(n,w)                              …or the base as WRITTEN
        gen(t,w) :- decorated(t,d), gen_alias(d,w)                              a project-local decorator
        gen(t,w) :- field(fl,t,…), decorated(fl,d), gen_alias(d,w)
        gen(t,"fluent_read") · gen(t,"ctor") :- typ(t,_,"record")               the shape alone generates them
    """
    tbl = gen_table(q, code); alias = _gen_alias(q, code)
    dec = _decorated(q); bn = _base_name(q)
    _memb, _od, _tf, _tid, by_tid = _members(q)
    anc = {}
    if _has(q, 'type_ancestors'):
        for t_, a_ in q("SELECT type_id, ancestor_type_id FROM type_ancestors"): anc.setdefault(t_, []).append(a_)
    kinds = {}
    for t, k in q("SELECT id, kind FROM symbols WHERE id IN ({})".format(','.join('?' * len(tids))), *tids):
        kinds[t] = k
    cats = {}
    if _has(q, 'types'):
        for t, c in q("SELECT id, category FROM types WHERE id IN ({})".format(','.join('?' * len(tids))), *tids):
            cats[t] = c or ''
    gen, src = {}, {}
    for t in tids:
        w, s = set(), set()
        for d in dec.get(t, ()):
            if d in tbl: w |= tbl[d]; s.add((d, 'a decoration on the type'))
            elif d in alias: w |= alias[d]; s.add((d, 'a project-local decorator wrapping one'))
        for u in anc.get(t, ()):
            for d in dec.get(u, ()):
                if d in tbl: w |= tbl[d]
        for fid, _n, k in by_tid.get(t, ()):
            if k not in NON_CALLABLE_KINDS: continue
            for d in dec.get(fid, ()):
                if d in tbl: w |= tbl[d]; s.add((d, 'a decoration on a field'))
                elif d in alias: w |= alias[d]
        for n in bn.get(t, ()):
            if n in tbl: w |= tbl[n]; s.add((n, 'a base class'))
        if kinds.get(t) == 'record' or 'RECORD' in cats.get(t, ''):
            w |= {'fluent_read', 'ctor'}
        if w: gen[t] = w
        if s: src[t] = sorted(s)
    return gen, src


def _accessors(name):
    """`accessor(fl,n,rw)` — the bean names, the fluent name, and the same name without a leading underscore."""
    cap = name[:1].upper() + name[1:]
    out = [('get' + cap, 'read'), ('is' + cap, 'read'), ('set' + cap, 'write'), (name, 'read')]
    if name.startswith('_') and len(name) > 1: out.append((name.lstrip('_'), 'read'))
    return out


_NAMED_SITES = {}
def named_sites(q):
    """`named_site(c,n,k,f,l)` — a call site whose name the engine did NOT bind to a client declaration: either
    unresolved, or sent to a library because the callee is GENERATED (a dataclass constructor is a call to the
    class itself). The generated-member rules look here, so an accessor is found whichever way it was classified.
    """
    key = id(q)
    if key not in _NAMED_SITES:
        idx = {}
        for c, nm, kind, f, l in q("""SELECT s.caller_id, s.callee_name, s.kind, s.file_path, s.start_line
                                      FROM call_sites s
                                      WHERE s.callee_name IS NOT NULL AND s.callee_name <> ''
                                        AND NOT EXISTS (SELECT 1 FROM call_edges e WHERE e.call_site_id = s.id
                                                          AND e.callee_provenance='client'
                                                          AND e.callee_method_id IS NOT NULL)"""):
            idx.setdefault((nm or '').split('.')[-1], []).append(
                (c, 'new' if kind in CTOR_KINDS else 'method', f, l))
        _NAMED_SITES[key] = idx
    return _NAMED_SITES[key]

GEN_DECOR = set(GENERATED)      # the names alone, where only membership matters

def stub_tests(q, depth, sets, stubs, rev=None):
    """test_stub(q,m) (impact.dl): a test that stubs a reached callable on a mock, and so names it without running it.
    The callable that writes the stub, and every callable lexically around it (a lambda's writer), is walked up the
    same edges as the closure; a test is found from what that reaches as a route ends: the test itself, a fixture of
    its type or a base type, or a helper of that type declared in a test file."""
    if not depth: return []
    tm, fx = sets
    ids = list(depth); xs = set()
    if stubs:
        for k in range(0, len(ids), 400):
            part = ids[k:k + 400]
            for sid, c in q(f"SELECT call_site_id, caller_id FROM call_edges WHERE callee_method_id IN ({','.join('?' * len(part))})", *part):
                if sid in stubs: xs.add(c)
    if not xs: return []
    near = set(xs)
    for x, f, a, b in q(f"SELECT id, file, line, end_line FROM symbols WHERE id IN ({','.join('?' * len(xs))})", *xs):
        if not f: continue
        near |= {r[0] for r in q("SELECT id FROM symbols WHERE file = ? AND line <= ? AND end_line >= ? AND id <> ?", f, a, b or a, x)}
    frontier = list(near)
    while frontier and rev is not None:
        nxt = []
        for b in frontier:
            for a, _t in rev.get(b, ()):
                if a not in near: near.add(a); nxt.append(a)
        frontier = nxt
    info = {}
    ph = ','.join('?' * len(near))
    for i, o, f in q(f"SELECT id, owner, file FROM symbols WHERE id IN ({ph})", *near): info[i] = (o, f)
    tfiles = {r[0] for r in q("SELECT DISTINCT file FROM symbols WHERE is_test = 1 AND file IS NOT NULL")}
    out = {m for m in near if m in tm}
    owners = {info[x][0] for x in near if x in info and info[x][0] and x not in tm and (x in fx or info[x][1] in tfiles)}
    if owners:
        sub = set(owners)
        if _has(q, 'type_ancestors'):
            tid = {r[0]: r[1] for r in q("SELECT display, type_id FROM symbols WHERE type_id IS NOT NULL AND method_id IS NULL")}
            disp = {v: k for k, v in tid.items()}
            want = {tid[o] for o in owners if o in tid}
            sub |= {disp[r[0]] for r in q("SELECT type_id, ancestor_type_id FROM type_ancestors") if r[1] in want and r[0] in disp}
        for m, o in q("SELECT id, owner FROM symbols WHERE method_id IS NOT NULL AND owner IS NOT NULL"):
            if m in tm and o in sub: out.add(m)
    return sorted(out)


def inherited_tests(q, hits):
    """`inherited_test(q,s,m,d) :- test_hit(q,m,d,_), owner(m,t), extends(s,t), typ(s,_,_), s != t` — the test
    classes that extend a class whose test was reached run that test too, in their own file."""
    if not hits: return []
    # the owner resolved the way the exporter does — through {display: type_id} with setdefault, first id wins —
    # not through methods.owner_type_id. The real id is more precise and gives 475 inheriting classes where the
    # rules give 458; see the note in tests_reaching.
    tid_of = {}
    for disp, tid in q("SELECT display, type_id FROM symbols WHERE type_id IS NOT NULL"): tid_of.setdefault(disp, tid)
    # `owner(m,t)` the way the exporter writes it: methods only, and the display walked up until a type answers
    def owner_tid(disp):
        while disp:
            if disp in tid_of: return tid_of[disp]
            disp = disp.rsplit('.', 1)[0] if '.' in disp else ''
        return None
    owner_id = {}
    for sid, owner in q("SELECT id, owner FROM symbols WHERE owner IS NOT NULL AND method_id IS NOT NULL"):
        t = owner_tid(owner)
        if t: owner_id[sid] = t
    subs = {}
    if _has(q, 'type_ancestors'):
        for tid, aid in q("SELECT type_id, ancestor_type_id FROM type_ancestors"):
            if tid != aid: subs.setdefault(aid, []).append(tid)
    istype = {r[0] for r in q("SELECT id FROM symbols WHERE type_id IS NOT NULL AND method_id IS NULL")}
    out = set()
    for m, d, _via in hits:
        t = owner_id.get(m)
        if not t: continue
        for sub in subs.get(t, ()):
            if sub in istype and sub != t: out.add((sub, m, d))
    return sorted(out)


NON_CALLABLE_KINDS = {'field', 'const', 'enum_member', 'variable'}

MEMBER_KINDS = {'FIELD', 'PROPERTY', 'ATTRIBUTE', 'METHOD', 'FUNCTION'}
CTOR_KINDS = {'new', 'anon_new', 'CONSTRUCTOR_CALL'}


SWITCH_RE = re.compile(r'\bswitch\s*[(\s]|\bmatch\s+\w+\s*:')
CONST_RE = re.compile(r'\b[A-Z][A-Z0-9_]{1,}\b')
_SWITCH_OVER = {}


def switch_over(q, tids, code):
    """`switch_over(m,t,arms)` — the callables that switch over an enum, and how many of its constants they name.

    The one relation an enum target rests on, and the reason an enum used to decline here: the exporter reads it
    from each callable's own text rather than from a table, because the parser mislabels switch arms. Same read,
    restricted to the enums actually asked about, so it is one pass over the callables instead of a table scan.

    Returns {type id: [(callable id, arms)…]}.
    """
    want = tuple(sorted(tids))
    key = (id(q), want)
    if key in _SWITCH_OVER: return _SWITCH_OVER[key]
    consts = {}
    for owner, name in q("SELECT owner, name FROM symbols WHERE kind='enum_member'"):
        if owner and name: consts.setdefault(owner, set()).add(name)
    # `enum_disp` is keyed on the DISPLAY, as the exporter builds it, and only the asked-for enums are kept
    enums = {}
    ph = ','.join('?' * len(want))
    for disp, tid in q(f"SELECT display, id FROM symbols WHERE kind='enum' AND type_id IS NOT NULL "
                       f"AND id IN ({ph})", *want):
        if disp and consts.get(disp): enums[disp] = tid
    out = {}
    if not enums: return _SWITCH_OVER.setdefault(key, out)
    for sid, f, ln, en in q("""SELECT id, file, line, end_line FROM symbols
                               WHERE method_id IS NOT NULL AND file IS NOT NULL AND line > 0"""):
        L = code(f)
        if not L or ln > len(L): continue
        body = '\n'.join(L[ln - 1:min(en or ln, len(L))])
        if not SWITCH_RE.search(body): continue
        names = set(CONST_RE.findall(body))
        for disp, tid in enums.items():
            hit = names & consts[disp]
            if hit: out.setdefault(tid, []).append((sid, str(len(hit))))
    return _SWITCH_OVER.setdefault(key, out)


def direct_for_newconst(q, tids, code, inside):
    """Rules 340/341 — a constant that DOES NOT EXIST YET (`Enum.<new>`).

        direct(q,c,"uses",cat("switches over it (",arms," of its constants named) — a new constant needs an arm
                              here"),"resolved","",0)                        :- switch_over(c,t,arms)
        direct(q,c,"uses","a member of the enum","alongside","",0)           :- callable_member(t,c)

    The question cannot be asked of a declaration, because the declaration is what the edit will add — so the
    impact is every switch that would silently fall through, plus the enum's own members.
    Returns (rows, switchers) — the switchers are seeded by rule 370 directly.
    """
    rows, switchers = [], set()
    sw = switch_over(q, tids, code)
    for t in tids:
        for c, arms in sw.get(t, ()):
            switchers.add(c)
            rows.append((c, 'uses', f"switches over it ({arms} of its constants named) — a new constant needs "
                                    f"an arm here", 'resolved', '', 0))
    _memb, _od, _tf, _tid, by_tid = _members(q)
    for t in tids:
        for m, _n, k in by_tid.get(t, ()):
            if k in NON_CALLABLE_KINDS: continue          # callable_member(t,c): k != field/const/enum_member/variable
            rows.append((m, 'uses', 'a member of the enum', 'alongside', '', 0))
    return sorted(set(rows)), switchers


def type_aliases(q):
    """`type_alias(a)` with each alias's span and name: file -> [(line, end, id)], and id -> name (#784).

    A TypeScript `type DraftState = ObjectState | MapState` is a declaration of its own, but no callable spans it, so
    the innermost-callable walk charged every name on its right-hand side to the module initializer. That lost the
    one hop that matters: the code that breaks when a union member changes names only the alias."""
    if not (_has(q, 'types') and _has(q, 'symbols')): return {}, {}
    spans, names = {}, {}
    for i, n, f, a, b in q("""SELECT s.id, s.name, s.file, s.line, s.end_line FROM symbols s JOIN types t ON t.id = s.id
                              WHERE t.category = 'TYPE_ALIAS_TYPE' AND s.file IS NOT NULL AND s.line > 0"""):
        spans.setdefault(f, []).append((a, b or a, i)); names[i] = n
    return spans, names


def _constructs_other(q, t, n, by_tid, rel):
    """{(caller, file, line)} where the caller constructs ANOTHER type named n and not t: a resolved constructor call, or an
    implicit `new T()` the engine names (ext_ctor_implicit_type, #1473). impact.dl's typeref_other: the type_ref row there
    keeps only the simple name, so `new App.Entities.Basket()` was also a by-name use of a view component `Basket`."""
    same = {r[0] for r in q("SELECT id FROM symbols WHERE name = ? AND type_id IS NOT NULL AND method_id IS NULL", n)}
    built = collections.defaultdict(set)                                   # (caller, file, line) -> the types built there
    ctor = {m: t2 for t2 in same for (m, _n, k) in by_tid.get(t2, ()) if k == 'constructor'}
    if ctor and _has(q, 'call_edges') and _has(q, 'call_sites'):
        ph = ','.join('?' * len(ctor))
        for c, m, f, l in q(f"""SELECT e.caller_id, e.callee_method_id, s.file_path, s.start_line FROM call_edges e
                                JOIN call_sites s ON s.id = e.call_site_id WHERE e.callee_method_id IN ({ph})""", *ctor):
            built[(c, rel(f) if f else '', l or 0)].add(ctor[m])
    if same and _has(q, 'ext_ctor_implicit_type') and _has(q, 'call_sites'):
        ph = ','.join('?' * len(same))
        for c, t2, f, l in q(f"""SELECT s.caller_id, x.c1, s.file_path, s.start_line FROM ext_ctor_implicit_type x
                                 JOIN call_sites s ON s.id = x.c0 WHERE x.c1 IN ({ph})""", *same):
            built[(c, rel(f) if f else '', l or 0)].add(t2)
    return {k for k, ts in built.items() if t not in ts}


def attribute_classes(q):
    """the classes an attribute application can name by its short form: C# writes `RouteAttribute` as `[Route]` (#1127)"""
    return {n for (n,) in q("SELECT DISTINCT name FROM symbols WHERE kind = 'class' AND name LIKE '%Attribute'")}


def typeref_name(name, ctx, attrs):
    """the type a type_refs row names. `[Route]` is RouteAttribute when the project declares that class, as the C#
    compiler resolves it; otherwise the name as written. Every other context is the name as written."""
    if ctx == 'ATTRIBUTE_TYPE' and name and not name.endswith('Attribute') and name + 'Attribute' in attrs:
        return name + 'Attribute'
    return name


def typeref_holder(at, spans, modules):
    """`typeref(c, …)`'s c for a type reference at (f, l): the innermost callable, except that a reference on a type
    alias's own lines, where the only callable spanning it is the module, belongs to the alias. An alias declared
    inside a function body keeps the function: that is where its users are."""
    def holder(f, l):
        c = at(f, l)
        if c is None or c in modules:
            best = None
            for a, b, i in spans.get(f, ()):
                if a <= l <= b and (best is None or b - a < best[0]): best = (b - a, i)
            if best: return best[1]
        return c
    return holder


def jsx_props(q):
    """`jsx_props(tag, n)`: the types an intrinsic element's attributes are checked against, read off the members of every
    `IntrinsicElements` interface the project declares — `h1: FormElementProps` — each name in the member's type, so
    `React.DetailedHTMLProps<React.FormHTMLAttributes<HTMLFormElement>, …>` gives FormHTMLAttributes too (#784)."""
    if not (_has(q, 'fields') and _has(q, 'types')): return set()
    out = set()
    for tag, tn in q("""SELECT f.name, f.type_name FROM fields f JOIN types t ON t.id = f.owner_type_id
                        WHERE t.name = 'IntrinsicElements' AND f.type_name IS NOT NULL AND f.type_name <> ''"""):
        out |= {(tag, n) for n in re.findall(r'(?:[\w$]+\.)*([A-Za-z_$][\w$]*)', tn)}
    return out


_JSX_OPEN = re.compile(r'<([a-z][\w-]*)(?=[\s/>])')
_JSX_AFTER_WORD = {'return', 'yield', 'await', 'throw', 'case', 'default', 'else'}   # `return <img/>` is an element


def jsx_tags(files, code, at, tags):
    """`jsx_tag(c, tag, f, l)`: an intrinsic element `<h1 …>` opened in a .tsx / .jsx file, charged to the callable it is
    rendered in. Only the tags an IntrinsicElements table names, and only where `<` cannot close a type argument or a
    comparison: the character before it is not an identifier, a `)`, a `]` or a `.` (`useState<boolean>`, `a<b`)."""
    rows = []
    if not tags: return rows
    for f in sorted(files):
        if not f.endswith(('.tsx', '.jsx')): continue
        text = '\n'.join(code(f)); nl = [i for i, ch in enumerate(text) if ch == '\n']
        for m in _JSX_OPEN.finditer(text):
            if m.group(1) not in tags: continue
            j = m.start() - 1
            while j >= 0 and text[j] in ' \t\r\n': j -= 1
            if j >= 0 and (text[j].isalnum() or text[j] in '_$)].'):
                w = re.search(r'[\w$]+$', text[max(0, j - 15):j + 1])
                if not (w and w.group(0) in _JSX_AFTER_WORD): continue
            l = bisect.bisect_left(nl, m.start()) + 1
            c = at(f, l)
            if c: rows.append((c, m.group(1), f, l))
    return rows


def discriminants(q):
    """`discriminant(t, k, v)`: t declares a property k whose type is the one string literal v — the tag of a
    discriminated union, `readonly kind: 'LiteralNode'` (#784)."""
    if not (_has(q, 'fields') and _has(q, 'types')): return set()
    out = set()
    for t, k, tn in q("""SELECT owner_type_id, name, type_name FROM fields
                         WHERE owner_type_id IS NOT NULL AND (type_name LIKE '''%''' OR type_name LIKE '"%"')"""):
        m = re.fullmatch(r"""\s*(['"])([^'"\\]+)\1\s*""", tn or '')
        if m: out.add((t, k, m.group(2)))
    return out


def keyed_literals(q, code, at, values):
    """`keyed_literal(c, k, v, f, l)`: an object literal inside c writes the property `k: 'v'` — the discriminant of a
    type it builds without naming it. Read from the literals table — only rows whose value is one of the known
    discriminant strings can match, so the numbers a v8 index adds never join (a literal
    type `kind: 'X'` in an interface is still not there), then confirmed on the line: `node.kind === 'X'` compares and
    builds nothing, so it is not a row."""
    rows = []
    if not values or not _has(q, 'literals'): return rows
    for v, f, l in q(f"SELECT DISTINCT value, file, line FROM literals WHERE value IN ({','.join('?' * len(values))})",
                     *sorted(values)):
        L = code(f); text = L[l - 1] if 0 < l <= len(L) else ''
        c = at(f, l)
        if not c: continue
        # the reader blanks a string's body, quotes included, so `kind: 'X'` reads as `kind:` and a run of blanks as
        # wide as the string; a reader that does not blank it leaves the quoted form
        w = len(v) + 2
        keys = re.findall(rf"""([A-Za-z_$][\w$]*)\s*:\s*(?:(['"]){re.escape(v)}\2|\s{{{w}}}(?=\s|[,}}]|$))""", text)
        rows.extend((c, k, v, f, l) for k, _q in keys)
    return sorted(set(rows))


SIG_CTX_WORDS = {'METHOD_PARAM': 'a parameter', 'METHOD_RETURN': 'the return type'}

def direct_for_type(q, tids, at, inside, textuse, importuse, rel, code=None):
    """`direct(q,c,role,why,cert,f,l)` for a TYPE target — who instantiates it, calls into it, names it.

    `at(file, line)` is the impact object's own innermost-callable walk and `rel(path)` its site-file mapping;
    both are handed in rather than rebuilt here, because a second implementation of the same span lookup is
    where this port has gone wrong most often.

    `inside` is inside_target(q,c): the target type's own body — its members and nested types. Every rule below
    ends in `!inside_target(q,c)`, so a change to the type is never reported as a dependent of itself.
    """
    rows = []
    memb, _od, _tf, _tid, by_tid = _members(q)
    names = {}
    for t in tids:
        r = q("SELECT name, kind FROM symbols WHERE id=?", t)
        if r: names[t] = (r[0][0], r[0][1])
    aspans, anames = type_aliases(q)
    holder = typeref_holder(at, aspans, {i for (i,) in q("SELECT id FROM symbols WHERE kind = 'module'")}
                            if aspans else set())
    attrs = attribute_classes(q)
    def trefs(n):
        short = n[:-len('Attribute')] if n.endswith('Attribute') else n
        return [r for r in q("SELECT name, file, line, context FROM type_refs WHERE line > 0 AND name IN (?, ?)", n, short)
                if typeref_name(r[0], r[3], attrs) == n]
    over, todo = set(), []                                  # alias_over(q, a), and the aliases still to expand
    sig_resolved = set()                                    # callables whose signature type_use resolves to it (273b)
    sig_at_line = set()                                     # (c, ctx) rule 273 names with a line: 273b adds no second row

    # ── a type the container INJECTS (rule 186) ────────────────────────────────────────────────────────────
    #   direct(q,c,"uses",cat("receives it by dependency injection (",kind,") — …"),"resolved","",0)
    #     :- target(q,"type",t,_), injected(t,c,kind), !inside_target(q,c)
    # Its consumers receive it with no call site the graph can see, so no other rule in `direct` reaches them.
    inj = _injected(q)
    for t in tids:
        for c, kind in sorted(inj.get(t, ())):
            if c in inside: continue
            rows.append((c, 'uses', f'receives it by dependency injection ({kind}) — the container hands it '
                                    f'over, no call site', 'resolved', '', 0))

    # ── a type another class REGISTERS as a bean ───────────────────────────────────────────────────────────
    #   direct(q,c,"uses",cat("registers it as a bean (",kind,"): …"),"resolved","",0)
    #     :- target(q,"type",t,_), registers(t,c,kind), !inside_target(q,c)
    # ── a type that DEFINES beans: who is injected with one of them ────────────────────────────────────────
    #   direct(q,c,"uses",cat("is injected with a bean this class defines (",kind,")"),"resolved","",0)
    #     :- target(q,"type",_,_), inside_target(q,m), bean_factory(m,bt), injected(bt,c,kind), !inside_target(q,c)
    bean_rows = set()
    regs = _registers(q)
    for t in tids:
        for c, kind in regs.get(t, ()):
            if c not in inside:
                bean_rows.add((c, 'uses', f'registers it as a bean ({kind}): the container creates it, no call site',
                               'resolved', '', 0))
    fac = _factories(q)
    for m in inside:
        for bt in fac.get(m, ()):
            for c, kind in inj.get(bt, ()):
                if c not in inside:
                    bean_rows.add((c, 'uses', f'is injected with a bean this class defines ({kind})', 'resolved', '', 0))
    rows += sorted(bean_rows)

    # ── the GENERATED accessors of the type's own fields: 276-277 ─────────────────────────────────────────
    #   gen(t,"get"|"set"), field(fl,t,…), accessor(fl,an,…), unresolved(c,an,k,f,l), !ctor_kind(k),
    #   !inside_target(q,c). `unresolved` here, not `named_site` — the type form is narrower than the field one.
    if code is not None:
        gen, _src = gen_of(q, tids, code)
        if gen:
            unres = {}
            for c, nm, k, sf, sl in q("""SELECT s.caller_id, s.callee_name, s.kind, s.file_path, s.start_line
                                         FROM call_sites s JOIN unresolved_sites u ON u.call_site_id=s.id
                                         WHERE s.callee_name IS NOT NULL AND s.callee_name<>''"""):
                unres.setdefault((nm or '').split('.')[-1], []).append((c, k, sf, sl))
            for t in tids:
                w = gen.get(t) or set()
                if not w & {'get', 'set'}: continue
                for _fid, fn, fk in by_tid.get(t, ()):
                    if fk not in NON_CALLABLE_KINDS or not fn: continue
                    for an, rw in _accessors(fn):
                        if rw == 'read' and 'get' in w: role, why = 'reads', f'calls the generated getter {an}()'
                        elif rw == 'write' and 'set' in w: role, why = 'writes', f'calls the generated setter {an}()'
                        else: continue
                        for c, k, sf, sl in unres.get(an, ()):
                            if k in CTOR_KINDS or c in inside: continue
                            rows.append((c, role, why, 'by name', rel(sf) if sf else '', sl or 0))

    # a barrel that re-exports it (rule 398), keyed on the type's NAME, not its display
    rows += reexport_rows(q, {n for n, _k in names.values() if n}, code, rel)

    # ── an ENUM type: the switches over it (rule 343) ──────────────────────────────────────────────────────
    #   direct(q,c,"uses",cat("switches over the enum (",arms," of its constants named)"),"resolved","",0)
    #     :- target(q,"type",t,_), typ(t,_,"enum"), switch_over(c,t,arms), !inside_target(q,c)
    if code is not None:
        enums = [t for t in tids if names.get(t, ('', ''))[1] == 'enum']
        if enums:
            sw = switch_over(q, enums, code)
            for t in enums:
                for c, arms in sw.get(t, ()):
                    if c in inside: continue
                    rows.append((c, 'uses', f'switches over the enum ({arms} of its constants named)',
                                 'resolved', '', 0))

    # ── the type's own members, reached through their callers ──────────────────────────────────────────────
    #   tmember(q,m,n,k) :- target(q,"type",t,_), member(t,m,n,k)
    #   267 produces "instantiates it" for a constructor · 268/269 "calls <n>" for everything else
    mem = [(m, n, k) for t in tids for (m, n, k) in by_tid.get(t, ())]
    if mem:
        mids = [m for m, _n, _k in mem]
        kind_of = {m: (n, k) for m, n, k in mem}
        mph = ','.join('?' * len(mids))
        for c, m, tier, f, l in q(f"""SELECT e.caller_id, e.callee_method_id, e.tier, s.file_path, s.start_line
                                      FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                                      WHERE e.callee_method_id IN ({mph}) AND e.callee_provenance='client'
                                      ORDER BY s.start_line""", *mids):
            if c in inside: continue
            n, k = kind_of.get(m, ('', ''))
            loc = rel(f) if f else ''
            if k == 'constructor':
                rows.append((c, 'produces', 'instantiates it', 'resolved', loc, l or 0))
            else:
                rows.append((c, 'uses', f'calls {n}',
                             'one of a set' if tier == 'multi_inferred' else 'resolved', loc, l or 0))

    for t in tids:
        n = names.get(t, ('', ''))[0]
        if not n: continue
        # 270 — an unresolved NEW site written with the type's name. The exporter normalises a site's kind to
        # 'new' or 'method' and keeps only the last dotted segment of the name, so ctor_kind(k) is k == 'new'.
        for c, nm, k, f, l in q("""SELECT s.caller_id, s.callee_name, s.kind, s.file_path, s.start_line
                                   FROM call_sites s JOIN unresolved_sites u ON u.call_site_id=s.id
                                   WHERE s.callee_name IS NOT NULL AND s.callee_name<>''"""):
            if (nm or '').split('.')[-1] != n or k not in CTOR_KINDS: continue
            if c in inside: continue
            rows.append((c, 'produces', 'instantiates it (unresolved site)', 'by name',
                         rel(f) if f else '', l or 0))
        # 271 / 272 — a reference to the name. A .class literal is how a framework produces the type; anything
        # else that is not a local and not a member access is a plain reference.
        if _has(q, 'refs'):
            for nm, f, l, kk, ek in q("""SELECT name, file, line, kind, entity_kind FROM refs
                                         WHERE line > 0 AND name = ?""", n):
                c = at(f, l)
                if not c or c in inside: continue
                e = 'CLASS_LITERAL' if kk == 'CLASS_LITERAL' else (ek or '')
                if e == 'CLASS_LITERAL':
                    rows.append((c, 'produces',
                                 'reflects on its .class — deserialization or a framework produces it here',
                                 'by name', f, l))
                elif e not in LOCAL_KINDS and e not in MEMBER_KINDS:
                    rows.append((c, 'uses', 'references it', 'by name', f, l))
        # 273 — the name written in a type position: the context says which (a field type, a parameter, a cast)
        if _has(q, 'type_refs'):
            other = _constructs_other(q, t, n, by_tid, rel)
            for nm, f, l, ctx in trefs(n):
                c = holder(f, l)
                if (c, f, l) in other: continue                     # typeref_other: the name at that line builds another type of it
                if c and c not in inside:
                    rows.append((c, 'uses', f'names it ({ctx})', 'by name', f, l)); sig_at_line.add((c, ctx))
                if c in anames and c not in inside and c not in over: over.add(c); todo.append(c)
        # 273b — a signature the engine RESOLVED to this type (#1422): `type_use` holds each parameter, return and
        # type-argument position with the type it names. Java writes no line into type_refs, so rule 273 matched none of
        # them and 274 below grepped the same signature and called it `text`, "may be a same-named other thing".
        #   direct(q,c,"uses",cat("names it in its signature (",ctx,")"),"resolved","",0)
        #     :- target(q,"type",t,_), type_use(_,t,ctx,depth,_,_,c,_,_,_), sig_ctx(ctx), !inside_target(q,c)
        if _has(q, 'type_use'):
            for c, ctx, depth in q("""SELECT DISTINCT owner_method_id, context, depth FROM type_use
                                      WHERE type_id = ? AND owner_method_id IS NOT NULL
                                        AND context IN ('METHOD_PARAM', 'METHOD_RETURN')""", t):
                if not c or c in inside: continue
                sig_resolved.add(c)
                if (c, ctx) in sig_at_line: continue        # rule 273 already names this signature at its line
                what = SIG_CTX_WORDS.get(ctx, ctx.lower())
                if depth and int(depth) > 0: what = f"a type argument of {what}"
                rows.append((c, 'uses', f'names it in its signature ({what})', 'resolved', '', 0))
        # 274 — the name in the text of a file the parser gave no line for
        for c, nm, f, l in textuse:
            if nm == n and c not in inside and c not in sig_resolved:
                rows.append((c, 'uses', 'names it (a signature or a declaration)', 'text', f, l))
    # the ALIAS HOP (#784): a type alias whose right-hand side names the target, directly or through another such
    # alias, and everything that names the alias. `function finalize(s: DraftState)` breaks when MapState changes
    # and never writes MapState.
    #   alias_over(q,a) :- target(q,"type",t,_), typ(t,n,_), typeref(a,n,_,_,_), type_alias(a), !inside_target(q,a)
    #   alias_over(q,a) :- alias_over(q,b), typ(b,n,_), typeref(a,n,_,_,_), type_alias(a), !inside_target(q,a)
    #   direct(q,c,"uses",cat("names ",an,", a type alias over it (",ctx,")"),"by name",f,l)
    #     :- alias_over(q,a), typ(a,an,_), typeref(c,an,ctx,f,l), c != a, !inside_target(q,c)
    while todo:
        b = todo.pop()
        for _nm, f, l, _ctx in trefs(anames[b]):
            c = holder(f, l)
            if c in anames and c not in inside and c not in over: over.add(c); todo.append(c)
    for a in sorted(over):
        an = anames[a]
        for _nm, f, l, ctx in trefs(an):
            c = holder(f, l)
            if c and c != a and c not in inside:
                rows.append((c, 'uses', f'names {an}, a type alias over it ({ctx})', 'by name', f, l))
    # an INTRINSIC ELEMENT whose attributes are checked against it (#784): `<h1 class="x">` never writes FormElementProps
    #   direct(q,c,"uses",cat("renders <",tag,">, whose attributes are checked against it"),"by name",f,l)
    #     :- target(q,"type",t,_), typ(t,n,_), jsx_props(tag,n), jsx_tag(c,tag,f,l), !inside_target(q,c)
    #   … and the same through a props type that extends it: cat("…checked against ",sn,", which extends it")
    #     :- target(q,"type",t,_), extends(s,t), typ(s,sn,_), jsx_props(tag,sn), jsx_tag(c,tag,f,l), !inside_target(q,c)
    props = jsx_props(q) if code is not None else set()
    if props:
        own = {names[t][0] for t in tids if t in names}
        subs = {} if not _has(q, 'type_ancestors') else {
            n: s for s, n in q(f"""SELECT a.type_id, s.name FROM type_ancestors a JOIN symbols s ON s.id = a.type_id
                                  WHERE a.ancestor_type_id IN ({','.join('?' * len(tids))})""", *tids)}
        why = {}
        for tag, n in props:
            if n in own: why.setdefault(tag, set()).add('it')
            if n in subs: why.setdefault(tag, set()).add(f'{n}, which extends it')
        files = {f for (f,) in q("SELECT DISTINCT file FROM symbols WHERE file LIKE '%.tsx' OR file LIKE '%.jsx'")}
        for c, tag, f, l in jsx_tags(files, code, at, set(why)):
            if c in inside: continue
            for w in sorted(why[tag]):
                rows.append((c, 'uses', f'renders <{tag}>, whose attributes are checked against {w}', 'by name', f, l))
    # an OBJECT LITERAL that carries its discriminant (#784): `freeze({ kind: 'LiteralNode', fragments })` builds a
    # LiteralNode and is checked against it, so an added required property breaks it; it never writes the name.
    #   direct(q,c,"produces",cat("builds an object literal with its tag ",k,": '",v,"'"),"by name",f,l)
    #     :- target(q,"type",t,_), discriminant(t,k,v), keyed_literal(c,k,v,f,l), !inside_target(q,c)
    #   … and through a subtype: cat("… with the tag ",k,": '",v,"' of ",sn,", which extends it")
    #     :- target(q,"type",t,_), extends(s,t), typ(s,sn,_), discriminant(s,k,v), keyed_literal(c,k,v,f,l), !inside_target(q,c)
    if code is not None and tids:
        disc = discriminants(q)
        tset = set(tids)
        sub = {} if not _has(q, 'type_ancestors') else {
            s: n for s, n in q(f"""SELECT a.type_id, s.name FROM type_ancestors a JOIN symbols s ON s.id = a.type_id
                                  WHERE a.ancestor_type_id IN ({','.join('?' * len(tids))})""", *tids)}
        want = {}
        for t, k, v in disc:
            if t in tset: want.setdefault((k, v), set()).add('')
            elif t in sub: want.setdefault((k, v), set()).add(f' of {sub[t]}, which extends it')
        if want:
            for c, k, v, f, l in keyed_literals(q, code, at, {v for _k, v in want}):
                if c in inside or (k, v) not in want: continue
                for w in sorted(want[(k, v)]):
                    rows.append((c, 'produces', f"builds an object literal with the tag {k}: '{v}'{w}", 'by name', f, l))
    # 275 — a name imported FROM the type (a static import), used here. Keyed on the imported member, not on the
    # type's own name, so it is not inside the per-type loop.
    for c, nm, f, l in importuse:
        if c not in inside: rows.append((c, 'uses', f'uses {nm}, imported from it', 'by name', f, l))
    return rows


QUALIFIED_REF_KINDS = {'FIELD_ACCESS', 'PROPERTY_ACCESS', 'ATTRIBUTE_ACCESS'}
TYPE_OR_CALL_KINDS = {'TYPE', 'METHOD', 'FUNCTION', 'CONSTRUCTOR', 'METHOD_CALL', 'METHOD_REFERENCE'}
SELF_QUALIFIERS = {'this', 'self', 'cls', 'super'}


def field_rec(q, fid):
    """`field(fl,t,n,f,l)` for one field id, rebuilt the way the exporter writes it.

    The id is the symbol's own id when it has one and `f:<rowid>` when it does not — and `field_type` is keyed on
    the rowid form ALWAYS, so `holds` through rule 154 only fires for fields with no id of their own. That is the
    exporter's own inconsistency, reproduced here rather than corrected, because correcting it changes answers.
    """
    memb, owner_disp, _tf, tid_of, _bt = _members(q)
    row = None
    if isinstance(fid, str) and fid.startswith('f:'):
        r = q("SELECT rowid, id, owner, name, file, line, kind FROM symbols WHERE rowid=?", int(fid[2:]))
        if r: row = r[0]
    else:
        r = q("""SELECT rowid, id, owner, name, file, line, kind FROM symbols WHERE id=?
                 AND method_id IS NULL AND type_id IS NULL""", fid)
        if r: row = r[0]
    if not row: return None
    _rid, _id, owner, name, f, l, kind = row
    t = tid_of.get(owner_disp(owner) or '') if owner else None
    if not t:                                   # a module-level declaration: its module node is its owner
        r = q("SELECT id FROM symbols WHERE kind='module' AND file=? LIMIT 1", f)
        t = r[0][0] if r else None
    return (t, name, f or '', l or 0, kind, _rid)


_SYM_IDX = {}
def _sym(q):
    """id -> (owner, method_id, name, display, file, line, end_line, kind), read once.

    `symbols.id` carries no index in the bundle, so every `WHERE id = ?` is a full table scan. One field target
    made 2,946 of them and spent 14.2 s of a 15 s query inside `SELECT owner, method_id FROM symbols WHERE id=?`.
    """
    key = id(q)
    if key not in _SYM_IDX:
        _SYM_IDX[key] = {r[0]: r[1:] for r in q("""SELECT id, owner, method_id, name, display, file, line,
                                                   end_line, kind FROM symbols""")}
    return _SYM_IDX[key]


_REL_IDX = {}
def _rel_index(q):
    """ancestors-up, nesting-in and each type's name, built ONCE per connection.

    `_declares` used to issue `type_ancestors WHERE type_id = ?` per call. Neither column is indexed, so each
    call scanned the table: 481 calls cost 15.6 s of a 31 s query. `_scope` rebuilt the whole down-map per field
    for the same reason.
    """
    key = id(q)
    if key not in _REL_IDX:
        up, down, nest_in = {}, {}, {}
        if _has(q, 'type_ancestors'):
            for a, b in q("SELECT type_id, ancestor_type_id FROM type_ancestors"):
                up.setdefault(a, []).append(b); down.setdefault(b, []).append(a)
        if _has(q, 'nesting'):
            for a, b in q("SELECT type_id, outer_type_id FROM nesting"):
                down.setdefault(b, []).append(a); nest_in.setdefault(b, []).append(a)
        nm = {i: n for i, n in q("SELECT id, name FROM symbols WHERE type_id IS NOT NULL AND method_id IS NULL")}
        _REL_IDX[key] = (up, down, nest_in, nm, {})
    return _REL_IDX[key]


def _scope(q, t):
    """`scope(t,t)` · `scope(t,s) :- scope(t,u), extends(s,u)` · `scope(t,s) :- scope(t,u), nested(s,u)` — a
    member of t is visible unqualified inside t, inside a subtype, and inside a type nested in either."""
    _up, down, _ni, _nm, _c = _rel_index(q)
    seen, stack = {t}, [t]
    while stack:
        u = stack.pop()
        for v in down.get(u, ()):
            if v not in seen: seen.add(v); stack.append(v)
    return seen


def _declares(q, t):
    """`declares(t,n)`: a member of t, a member of anything t extends, or a nested type of that name.

    Keyed on the type ID, because `member(t,_,n,_)` is. Falling back to `WHERE owner = <display>` merges every
    class that shares a display: one measured Java server has two test classes of one display and only one of them extends the base that
    declares the constant, so the display lookup shadowed 18 rows the rules report.
    """
    up, _down, nest_in, nm, memo = _rel_index(q)
    if t in memo: return memo[t]
    _memb, _od, _tf, _tid, by_tid = _members(q)
    out = set()
    for u in [t] + list(up.get(t, ())):
        out |= {n for _c, n, _k in by_tid.get(u, ()) if n}
    for x in nest_in.get(t, ()):                              # a nested type of that name is a member too
        if nm.get(x): out.add(nm[x])
    memo[t] = out
    return out


PERSIST_WORDS = {
    'direct':     'its persistence query names the property: a rename breaks the query when it is parsed, not the compile',
    'nested':     'its persistence query reads it through an association path',
    'projection': 'its persistence query selects the whole entity, which loads this column',
}

def direct_for_field(q, fids, at, code, lines, inside, rel):
    """`direct` for a FIELD target — 33 rules, the largest kind. A field has no call edges of its own, so almost
    everything here is a reference judged by WHERE it is and HOW it is written.

      fref(q,c,rk,f,l)  a reference to the field's name that is not a local, not a type and not a call, and is
                        not the declaration itself. `rk` is "qualified" (obj.name) or "bare" (name).
      in scope          the reference sits inside the owning type, a subtype, or a type nested in one — the
                        strongest a field reference gets, because the name resolves there.
      by name           it does not, so the name alone carries it.

    Returns (rows, seeds_extra, direct_edges).
    """
    rows, de = [], []
    memb, _od, _tf, tid_of, by_tid = _members(q)
    sym = _sym(q)
    # `fref(q,c,rk,f,l)` does NOT carry the declaration it came from:
    #   fref(q,c,rk,f,l) :- target(q,"field",fl,_), field(fl,_,n,ff,fll), ref(c,n,rk,ek,f,l), …, (f != ff ; l != fll)
    # so when a query resolves to SEVERAL declarations of one name, the line guard only has to be satisfied by
    # ONE of them, and the `scope` test downstream re-joins `field(fl,t,…)` over all of them independently. A
    # reference sitting on declaration A's own line is therefore still a row — B elsewhere satisfies the guard.
    # Pairing the two legs per declaration is more precise and does NOT match: two rows on a name declared 32
    # times across the tree. The guard is per NAME, not per declaration.
    decl_sites = {}
    for f_ in fids:
        r_ = field_rec(q, f_)
        if r_ and r_[1]: decl_sites.setdefault(r_[1], set()).add((r_[2], r_[3]))
    # const_handed / const_route / const_route_byname in dl/impact.dl: a const written in a HANDLER POSITION of a route
    # call (`route_arg`) whose declaration holds a function (`callable_const`). Registered when the function it holds
    # (`init_wrapper` + `returns_fn`, or `init_alias`) is what that line hands over; by name otherwise. Like the rules,
    # keyed on the QUERY: any target declaration qualifies the site.
    route_why, rargs, handed_to, holds, callable_names = {}, set(), collections.defaultdict(set), set(), set()
    if decl_sites:
        rargs = ax_registration.route_args(q, code, rel)
        decls = sorted({(f_, l_, n_) for n_, ss in decl_sites.items() if n_ in {x[3] for x in rargs} for f_, l_ in ss})
        fcall, fwrap, falias = ax_registration.const_values(q, code, decls, rel)
        callable_names = {n_ for f_, l_, n_ in decls if (f_, l_) in fcall}
        if callable_names:
            for _d, rf_, rl_, k_, _key, w_ in ax_registration.registrations(q, rel):
                if k_ == 'route': route_why[(rf_, rl_)] = w_
            ret_of = collections.defaultdict(set)
            for w_, m_ in ax_registration.returned_functions(q): ret_of[w_].add(m_)
            for f_, l_, w_ in fwrap:
                if (f_, l_) in fcall: holds.update(ret_of.get(w_, ()))                      # const_holds :- init_wrapper, returns_fn
            for f_, l_, an_ in falias:                                                      # const_holds :- init_alias, named
                if (f_, l_) in fcall: holds.update(m_ for (m_,) in q("SELECT method_id FROM symbols WHERE name = ? AND method_id IS NOT NULL", an_))
            for c_, m_, fp_, l_, e_ in q("""SELECT e.caller_id, e.callee_method_id, s.file_path, s.start_line, s.end_line FROM call_edges e JOIN call_sites s ON s.id = e.call_site_id
                                        WHERE e.tier = 'callback_registered' AND e.callee_provenance = 'client' AND e.callee_method_id IS NOT NULL"""):
                if m_ in holds:
                    for ln_ in ax_edges.site_lines(l_, e_): handed_to[(c_, rel(fp_) if fp_ else '', ln_)].add(m_)    # handoff_at
    reg_cert = ax_edges.direct_cert('callback_registered')
    for fid in fids:
        rec = field_rec(q, fid)
        if not rec: continue
        t, n, ff, fll, fkind, rid = rec
        if not n: continue
        scope = _scope(q, t) if t else set()
        # `!declares(s, n)` in rules 233/235/238 is on **s, the CALLER's owning type**, not on the field's owner:
        # the test is whether the enclosing type has a member of that name ITSELF, which would shadow the
        # reference. Computing it once for t instead suppressed every row whose caller lives elsewhere — `date`
        # is a member of the target's own type, so one lookup killed all 19 `input.date` rows.
        _dec_cache = {}
        def declares_of(s_):
            if s_ not in _dec_cache: _dec_cache[s_] = _declares(q, s_) if s_ else set()
            return _dec_cache[s_]
        # ── fref: every reference to the name, attributed to its innermost callable ────────────────────────
        fref = []
        if _has(q, 'refs'):
            for nm, rf, rl, kk, ek in q("""SELECT name, file, line, kind, entity_kind FROM refs
                                           WHERE line > 0 AND name = ?""", n):
                e = 'CLASS_LITERAL' if kk == 'CLASS_LITERAL' else (ek or '')
                if e in LOCAL_KINDS: continue
                if e in TYPE_OR_CALL_KINDS and not (fkind == 'enum_member' and e == 'TYPE'): continue
                # the declaration itself — unless another declaration of the same name is written elsewhere,
                # which is what the rule's `(f != ff ; l != fll)` actually asks
                if decl_sites.get(n, {(ff, fll)}) == {(rf, rl)}: continue
                c = at(rf, rl)
                if not c: continue
                rk = 'qualified' if kk in QUALIFIED_REF_KINDS else 'bare'
                fref.append((c, rk, rf, rl, e))
        owner_of = {}
        for c, _rk, _f, _l, _e in fref:
            if c in owner_of: continue
            # `owner(m,t)` exists only for a symbol that is a METHOD and carries an owner — the exporter writes
            # no owner row for a type. An anonymous class is a type, so a reference attributed to one has NO
            # owner and takes rule 240 (`!owner(c,_)`), not 238. Reading the owner column regardless of kind
            # sent it down 238 and `declares` then suppressed it: 7 rows on each of three MAPPER fields.
            row = sym.get(c)
            if row and row[0] and row[1]:
                d = _od(row[0])
                owner_of[c] = tid_of.get(d) if d else None
            else:
                owner_of[c] = None
        tname = sym.get(t, (None, None, None))[2] if t else None
        # 228-240 are SEPARATE rules over the same fref row and they UNION: a qualified reference outside the
        # scope can be both `in scope` (231, the qualifier is the owner's own type name) and `by name` (233, some
        # other qualifier). Written as an if/elif chain this picked one and lost 19 rows on one field alone.
        typenames = {r[0] for r in q("SELECT name FROM symbols WHERE type_id IS NOT NULL AND name IS NOT NULL")}
        # shadowed_in(fl,n,f): the files declaring ANOTHER field of this name, or a function of this name other than
        # in the field's own file, whose bare reads are their own
        own_decl = {r[0] for r in q("""SELECT file FROM symbols WHERE name = ? AND rowid <> ? AND method_id IS NULL AND type_id IS NULL
                                       AND kind IN ('field','const','enum_member','variable')""", n, rid)}
        own_decl |= {r[0] for r in q("SELECT file FROM symbols WHERE name = ? AND method_id IS NOT NULL AND file IS NOT NULL", n) if r[0] != ff}
        for c, rk, rf, rl, _e in fref:
            s_ = owner_of.get(c)
            if (rf, rl) in route_why and n in callable_names and (c, rf, rl, n) in rargs:   # const_handed: bare or qualified
                if handed_to.get((c, rf, rl)):
                    rows.append((c, 'uses', route_why[(rf, rl)], reg_cert, rf, rl))
                    de += [(c, m_) for m_ in handed_to[(c, rf, rl)]]          # direct_edge(q,c,m) :- const_route_edge
                    continue
                rows.append((c, 'uses', route_why[(rf, rl)], 'by name', rf, rl))   # const_route_byname
                continue
            role, why = ('uses', 'writes/reads it') if rk == 'qualified' else ('reads', 'reads it')
            in_scope = (s_ is not None and s_ in scope) or (c in scope)
            if in_scope:                                                      # 228 / 229
                rows.append((c, role, why, 'in scope', rf, rl))
            if rk == 'qualified' and s_ is not None and s_ not in scope:
                quals = _qualifiers(code, rf, rl, n)
                if tname and tname in quals:                                  # 231
                    rows.append((c, 'uses', 'writes/reads it', 'in scope', rf, rl))
                if n not in declares_of(s_):
                    # 233 — a qualifier that is neither the owner's type nor any other type nor `this`/`self`
                    if any(qn != tname and qn not in typenames and qn not in SELF_QUALIFIERS for qn in quals):
                        rows.append((c, 'uses', 'writes/reads it', 'by name', rf, rl))
                    if not quals:                                             # 235 — no qualifier on the line
                        rows.append((c, 'uses', 'writes/reads it', 'by name', rf, rl))
            # the same in a callable with no owner type (a module, a module-level function): `!owner(c, _)` rules
            if rk == 'qualified' and s_ is None and c not in scope:
                quals = _qualifiers(code, rf, rl, n)
                if tname and tname in quals:
                    rows.append((c, 'uses', 'writes/reads it', 'in scope', rf, rl))
                if tname and any(qn != tname and qn not in typenames and qn not in SELF_QUALIFIERS for qn in quals):
                    rows.append((c, 'uses', 'writes/reads it', 'by name', rf, rl))
                if not quals:
                    rows.append((c, 'uses', 'writes/reads it', 'by name', rf, rl))
            if rk == 'bare':
                if s_ is not None and s_ not in scope and n not in declares_of(s_):   # 238
                    rows.append((c, 'reads', 'reads it', 'by name', rf, rl))
                if s_ is None and c not in scope and rf not in own_decl:       # 240
                    rows.append((c, 'reads', 'reads it', 'by name', rf, rl))
        # ── the accessors the convention gives the field, and their callers (242 / 243) ────────────────────
        for an, role_ in _accessors(n):
            ids_ = [a for (a, nm, _k) in by_tid.get(t, ()) if nm == an] if t else []
            if not ids_: continue
            aph = ','.join('?' * len(ids_))
            # a generated builder / fluent setter is not a read door (gen_setter, impact.dl)
            rids = [a for a in ids_ if not (role_ == 'read' and _gen_setter(a))]
            rph = ','.join('?' * len(rids))
            for c, f_, l_ in (q(f"""SELECT e.caller_id, s.file_path, s.start_line
                                   FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                                   WHERE e.callee_method_id IN ({rph}) AND e.callee_provenance='client'
                                   ORDER BY s.start_line""", *rids) if rids else ()):
                verb = 'reads' if role_ == 'read' else 'writes'
                rows.append((c, verb, f'{verb} it through {an}()', 'resolved', rel(f_) if f_ else '', l_ or 0))
            de += [(c, a) for c, a in q(f"""SELECT DISTINCT caller_id, callee_method_id FROM call_edges
                                            WHERE callee_method_id IN ({aph})
                                              AND callee_provenance='client'""", *ids_)]
        # ── 251: the name written in a string literal ──────────────────────────────────────────────────────
        if _has(q, 'literals'):
            for v, lf, ll in q("""SELECT value, file, line FROM literals
                                  WHERE value = ? AND length(value) < 64""", n):
                c = at(lf, ll)
                if c:
                    rows.append((c, 'uses',
                                 'names it in a string literal (serialization? a map key? a request key?)',
                                 'text', lf, ll))
        # ── 255 / 256: who constructs the owning type ──────────────────────────────────────────────────────
        if t and tname:
            ctors = [a for (a, _nm, k) in by_tid.get(t, ()) if k == 'constructor']
            if ctors:
                cph = ','.join('?' * len(ctors))
                for c, f_, l_ in q(f"""SELECT e.caller_id, s.file_path, s.start_line
                                       FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                                       WHERE e.callee_method_id IN ({cph}) AND e.callee_provenance='client'
                                       ORDER BY s.start_line""", *ctors):
                    rows.append((c, 'produces', f'constructs {tname}', 'resolved',
                                 rel(f_) if f_ else '', l_ or 0))
                de += [(c, k) for c, k in q(f"""SELECT DISTINCT caller_id, callee_method_id FROM call_edges
                                                WHERE callee_method_id IN ({cph})
                                                  AND callee_provenance='client'""", *ctors)]
            for c, nm, k, f_, l_ in q("""SELECT s.caller_id, s.callee_name, s.kind, s.file_path, s.start_line
                                         FROM call_sites s JOIN unresolved_sites u ON u.call_site_id=s.id
                                         WHERE s.callee_name IS NOT NULL AND s.callee_name<>''"""):
                if (nm or '').split('.')[-1] == tname and k in CTOR_KINDS:
                    # `… , !gen(t,"ctor")` — when the constructor is GENERATED the site is rule 249's row
                    if code is not None and 'ctor' in (gen_of(q, [t], code)[0].get(t) or set()): continue
                    rows.append((c, 'produces', f'constructs {tname} (unresolved site)', 'by name',
                                 rel(f_) if f_ else '', l_ or 0))
            if _has(q, 'refs'):
                for rf, rl in q("""SELECT file, line FROM refs
                                   WHERE name=? AND kind='CLASS_LITERAL' AND line > 0""", tname):
                    c = at(rf, rl)
                    if c:
                        rows.append((c, 'produces',
                                     f'reflects on {tname}.class — deserialization or a framework produces it here',
                                     'by name', rf, rl))
            # 258-260: and the same for every type that HOLDS one — a new shape of the field has to be
            # produced wherever a holder is built, which is usually further out than the owner's constructors.
            hs = sorted(_holds(q, t, tname, lines))
            # one lookup for every holder, not one per holder: a common type is held by thousands (ObjectMapper
            # by 4,306 on jackson) and the per-id query alone was 4,306 round trips.
            hname = {}
            for i in range(0, len(hs), 500):
                chunk = hs[i:i + 500]
                for hid, hn in q(f"SELECT id, name FROM symbols WHERE id IN ({','.join('?' * len(chunk))})",
                                 *chunk):
                    if hn: hname[hid] = hn
            hctors = {h: [a for (a, _nm, k) in by_tid.get(h, ()) if k == 'constructor'] for h in hs}
            allc = [a for v in hctors.values() for a in v]
            # ONE pass over the site tables for ALL holders. Querying per holder re-scanned every call site in
            # the bundle once per holder — 30 holders on a jackson field took the query from 2 s to 32 s.
            site_of = {}
            if allc:
                aph = ','.join('?' * len(allc))
                for c, cal, f_, l_ in q(f"""SELECT e.caller_id, e.callee_method_id, s.file_path, s.start_line
                                            FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                                            WHERE e.callee_method_id IN ({aph}) AND e.callee_provenance='client'
                                            ORDER BY s.start_line""", *allc):
                    site_of.setdefault(cal, []).append((c, f_, l_))
            hnames = set(hname.values())
            unres = {}
            if hnames:
                for c, nm, k, f_, l_ in q("""SELECT s.caller_id, s.callee_name, s.kind, s.file_path, s.start_line
                                             FROM call_sites s JOIN unresolved_sites u ON u.call_site_id=s.id
                                             WHERE s.callee_name IS NOT NULL AND s.callee_name<>''"""):
                    base = (nm or '').split('.')[-1]
                    if base in hnames and k in CTOR_KINDS: unres.setdefault(base, []).append((c, f_, l_))
            lits = {}
            if hnames and _has(q, 'refs'):
                nl = sorted(hnames); nph = ','.join('?' * len(nl))
                for nm, rf, rl in q(f"""SELECT name, file, line FROM refs
                                        WHERE name IN ({nph}) AND kind='CLASS_LITERAL' AND line > 0""", *nl):
                    lits.setdefault(nm, []).append((rf, rl))
            for h in hs:
                hn = hname.get(h)
                if not hn: continue
                for a in hctors[h]:
                    for c, f_, l_ in site_of.get(a, ()):
                        rows.append((c, 'produces', f'constructs {hn}, which holds {tname}', 'resolved',
                                     rel(f_) if f_ else '', l_ or 0))
                    de += [(c, a) for c, _f, _l in site_of.get(a, ())]
                for c, f_, l_ in unres.get(hn, ()):
                    rows.append((c, 'produces', f'constructs {hn}, which holds {tname} (unresolved site)',
                                 'by name', rel(f_) if f_ else '', l_ or 0))
                for rf, rl in lits.get(hn, ()):
                    c = at(rf, rl)
                    if c:
                        rows.append((c, 'produces',
                                     f'reflects on {hn}.class, which holds {tname} — deserialization '
                                     f'produces the value here', 'by name', rf, rl))
    # ── the GENERATED members of the owning type: 245-249 ─────────────────────────────────────────────────
    #   245  gen(t,"get"),  accessor(fl,an,"read"),  named_site(c,an,k,…), !ctor_kind(k)
    #   246  gen(t,"set"),  accessor(fl,an,"write"), named_site(c,an,k,…), !ctor_kind(k)
    #   247  gen(t,"builder" | "fluent"), named_site(c,n,k,…), !ctor_kind(k)
    #   248  gen(t,"fluent_read"),        named_site(c,n,k,…), !ctor_kind(k)
    #   249  gen(t,"ctor"), typ(t,tn,_),  named_site(c,tn,k,…)          — no ctor guard: this one IS the ctor
    # None of these has a declaration to point at, so nothing else in `direct` reaches them.
    if code is not None:
        owners = sorted({r[0] for r in (field_rec(q, f_) for f_ in fids) if r and r[0]})
        gen, _src = gen_of(q, owners, code) if owners else ({}, {})
        if gen:
            sites = named_sites(q)
            by_tid_ = _members(q)[4]
            tnames = dict(q("SELECT id, name FROM symbols WHERE id IN ({})".format(','.join('?' * len(owners))),
                            *owners))
            for f_ in fids:
                r_ = field_rec(q, f_)
                if not r_: continue
                t_, n_ = r_[0], r_[1]
                w = gen.get(t_) or set()
                if not (w and n_): continue
                for an, rw in _accessors(n_):
                    if rw == 'read' and 'get' in w: legs = [('reads', f'calls the generated getter {an}() — receiver not typed')]
                    elif rw == 'write' and 'set' in w: legs = [('writes', f'calls the generated setter {an}() — receiver not typed')]
                    else: legs = []
                    for role, why in legs:
                        for c, k, sf, sl in sites.get(an, ()):
                            if k == 'new': continue
                            rows.append((c, role, why, 'by name', rel(sf) if sf else '', sl or 0))
                if w & {'builder', 'fluent'}:
                    # the setter the engine resolved (#1409), and whether it is modelled at all (gen_modelled)
                    sids = [a for (a, nm, _k) in by_tid_.get(t_, ()) if nm == n_ and _gen_setter(a)]
                    if sids:
                        sph = ','.join('?' * len(sids))
                        for c, f_, l_, ti in q(f"""SELECT e.caller_id, s.file_path, s.start_line, e.tier
                                                  FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                                                  WHERE e.callee_method_id IN ({sph})
                                                    AND e.callee_provenance='client'
                                                  ORDER BY s.start_line""", *sids):
                            rows.append((c, 'writes', f'sets it through the generated builder / fluent {n_}()',
                                         'one of a set' if ti == 'multi_inferred' else 'resolved',
                                         rel(f_) if f_ else '', l_ or 0))
                    for c, k, sf, sl in sites.get(n_, ()):
                        if k == 'new': continue
                        if sids:
                            rows.append((c, 'uses', f'calls a same-named {n_}() that the engine did not place on '
                                                    f"this type's builder or accessors",
                                         'by name', rel(sf) if sf else '', sl or 0))
                        else:
                            rows.append((c, 'writes', f'sets it through the generated builder / fluent {n_}()',
                                         'by name', rel(sf) if sf else '', sl or 0))
                if 'fluent_read' in w:
                    for c, k, sf, sl in sites.get(n_, ()):
                        if k == 'new': continue
                        rows.append((c, 'reads', f'reads it through the generated accessor {n_}()',
                                     'by name', rel(sf) if sf else '', sl or 0))
                if 'ctor' in w:
                    for c, k, sf, sl in sites.get(tnames.get(t_) or '', ()):
                        rows.append((c, 'writes', 'passes it to the generated constructor', 'by name',
                                     rel(sf) if sf else '', sl or 0))
    # a persistence query that names the property (#1461, #1462): a repository method whose derived name or query
    # text reads it, or a whole-entity select that loads it. Renaming the property breaks the query when it is parsed,
    # not the compile, and no call or reference connects them.
    #   direct(q,m,"reads",w,"resolved","",0) :- target(q,"field",fl,_), persist_field(m,fl,how), persist_words(how,w),
    #     !inside_target(q,m)
    if _has(q, 'ext_persistence_field'):
        fph = ','.join('?' * len(fids))
        for m, how in q(f"SELECT DISTINCT c0, c2 FROM ext_persistence_field WHERE c1 IN ({fph})", *fids):
            if m in inside or how not in PERSIST_WORDS: continue
            rows.append((m, 'reads', PERSIST_WORDS[how], 'resolved', '', 0))
    # a barrel that re-exports the field's name (rule 397)
    fnames = {r[1] for r in (field_rec(q, f_) for f_ in fids) if r and r[1]}
    rows += reexport_rows(q, fnames, code, rel)
    return rows, de



def _holds(q, t, tname, lines):
    """`holds(h,t)`: type h has a FIELD whose type is t — a value of t is produced whenever an h is.

      152  a FIELD_TYPE type-reference naming t, attributed to a callable whose owner is h
      154  the type written on a field's own declaration line (`field_type`), naming the DECLARING type
      158  the file-scoped fallback, used ONLY where no field declaration in that file could be read at all

    `field_type` is keyed on the `f:<rowid>` form of the id always, while `field` uses the symbol's own id when
    it has one — so both 154 and `file_field_typed` only see fields with NO id of their own. Counting every field
    whose declaration line parses made `file_field_typed` true almost everywhere and suppressed 158, which is the
    leg that actually fires: on jackson it supplies all 30 holders of SettableBeanProperty and the other two
    supply none.
    """
    memb, owner_disp, _tf, tid_of, _bt = _members(q)
    out = set()
    if not (t and tname and _has(q, 'type_refs')): return out
    # 152 — the callable carrying the reference, through its owner
    for rf, rl in q("""SELECT file, line FROM type_refs
                       WHERE name=? AND context='FIELD_TYPE' AND line > 0""", tname):
        r = q("""SELECT owner FROM symbols WHERE file=? AND line<=? AND end_line>=?
                 AND method_id IS NOT NULL AND owner IS NOT NULL
                 ORDER BY (end_line-line) LIMIT 1""", rf, rl, rl)
        if r:
            h = tid_of.get(owner_disp(r[0][0]) or '')
            if h: out.add(h)

    def field_typed(ffile, fname, fline):
        """the `field_type` regex on the RAW line, which is what the exporter reads — `self.lines`, not the
        comment-and-string-blanked `self.code`. Using the blanked source was both wrong and the reason a query
        on a widely-held type took 32 s: blanking 537 candidate files dominated everything else."""
        L = lines(ffile)
        line = L[fline - 1] if 0 < fline <= len(L) else ''
        if not (fname and line): return None
        m = re.search(rf'([A-Za-z_$][\w$.]*)\s*(?:<[^;=]*>)?\s*(?:\[\s*\])*\s+{re.escape(fname)}\s*[;=,)]', line)
        if not m: m = re.search(rf'{re.escape(fname)}\s*:\s*([A-Za-z_$][\w$.]*)', line)
        return m.group(1).split('.')[-1] if m else None

    # 154 — only fields with no id of their own can join field_type
    for owner, fname, ffile, fline in q("""SELECT owner, name, file, line FROM symbols
                                           WHERE method_id IS NULL AND type_id IS NULL AND id IS NULL
                                           AND kind IN ('field','const','enum_member','variable')
                                           AND file IS NOT NULL AND line > 0"""):
        if field_typed(ffile, fname, fline) == tname and owner:
            h = tid_of.get(owner_disp(owner) or '')
            if h and h != t: out.add(h)
    # 158 — the file-scoped fallback, per candidate file only
    for (rf,) in q("""SELECT DISTINCT file FROM type_refs
                      WHERE name=? AND context='FIELD_TYPE' AND (line IS NULL OR line = 0)""", tname):
        typed = any(field_typed(ff, fn, fl)
                    for fn, ff, fl in q("""SELECT name, file, line FROM symbols
                                           WHERE file=? AND method_id IS NULL AND type_id IS NULL AND id IS NULL
                                           AND kind IN ('field','const','enum_member','variable') AND line > 0""",
                                        rf))
        if typed: continue                                            # !file_field_typed(f)
        for (h,) in q("""SELECT id FROM symbols WHERE file=?
                         AND ((type_id IS NOT NULL AND method_id IS NULL) OR kind='module')""", rf):
            if h != t: out.add(h)
    return out


def _accessors(n):
    """`accessor(fl,an,role)` — the names a convention would give this field, exactly as the exporter derives
    them: the bean pair, the wither, the fluent name, the same name without a leading underscore, and for a
    boolean named `isX` the setter and wither without the `is` (#1404)."""
    cap = n[:1].upper() + n[1:]
    out = [('get' + cap, 'read'), ('is' + cap, 'read'), ('set' + cap, 'write'), ('with' + cap, 'write'), (n, 'read')]
    if n.startswith('_') and len(n) > 1: out.append((n.lstrip('_'), 'read'))
    if _IS_PREFIXED.match(n): out += [('set' + n[2:], 'write'), ('with' + n[2:], 'write')]
    return out


_IS_PREFIXED = re.compile(r'^is[A-Z]')


def _gen_setter(a):
    """`gen_setter(a)`: a GENERATED one-argument member: a builder or fluent setter when named like the field."""
    return bool(a) and a.startswith('generated:') and a.endswith('/1')


def _qualifiers(code, f, l, n):
    """`qualifier(f,l,n,qn)` — what is written before `.n` on that line, from the blanked source."""
    L = code(f) if f else []
    text = L[l - 1] if 0 < l <= len(L) else ''
    return set(re.findall(rf'([A-Za-z_$][\w$]*)\s*\.\s*{re.escape(n)}\b', text))

def _same_file_members(q, own_tid, f):
    """`type_in_file(t,f), type_in_file(t2,f), t2 != t, callable_member(t2,c)` — the callables of the OTHER types
    declared in file f, yielded as (c, t2).

    Keyed on the type SYMBOL ID, because that is what the rule joins on, and the exporter builds its two maps
    from different row sets: `tid_of` from anything carrying a type_id (a method row can), `type_in_file` from
    the type rows only (method_id IS NULL) plus the module nodes. Keying this on the display instead moved 179
    rows off one target in a large Java server and pulled 168 others in.

    Iterating the symbols IN f is also not the same thing and loses rows: `member(t2,c)` resolves the owner
    display to ONE type id, first id wins, so a type in f owns every method written with that owner display —
    including ones in another file entirely. One large Java server has two abstract test classes of one display in different
    modules, and 24 of the members the rules report for the one in f are written in the other.
    """
    _memb, _od, _tf, _tid, by_tid = _members(q)
    for (t2,) in q("""SELECT id FROM symbols WHERE file=?
                      AND ((type_id IS NOT NULL AND method_id IS NULL) OR kind='module')""", f):
        if t2 == own_tid: continue
        for (c, _n, _k) in by_tid.get(t2, ()):
            if _k in NON_CALLABLE_KINDS: continue     # callable_member(t2,c): k != field/const/enum_member/variable
            yield c, t2


def _alongside_for_type(q, tids, inside, target_fields=(), at=None):
    """`alongside` for a TYPE target, where `target_owner(q,t)` is the type itself.

    Two of the three alongside rules collapse here. `is_target_decl` has no rule for a type target, so
    `target_field` is empty, so `shares_field` is empty and no row is ever worded "…, using the same field X".
    And rule 329's siblings are the type's OWN callable members, every one of which is inside the type's span and
    therefore excluded by `!inside_target`. What is left in practice is rule 330: the callables of the OTHER
    types declared in the same file.
    """
    rows = []
    memb, owner_disp, tfile, tid_of, by_tid = _members(q)
    disp_of = {}
    for t in tids:
        r = q("SELECT display, file FROM symbols WHERE id=?", t)
        if r: disp_of[t] = (r[0][0], r[0][1])
    # shares_field(q,c,n) :- target_field(q,n), ref(c,n,_,ek,_,_), !local_kind(ek), callable_member(t,c)
    # `target_field` is empty for a TYPE target (is_target_decl has no rule for one) but is the field's own name
    # for a FIELD target, and rule 329 only emits the plain wording for a sibling that shares NOTHING. One row per
    # shared name, because shares_field is keyed on the field.
    shared = {}
    if target_fields and at is not None and _has(q, 'refs'):
        members = {c for t in tids for (c, _n, _k) in by_tid.get(t, ())}
        for nm in sorted(set(target_fields)):
            for rf, rl, ek in q("""SELECT file, line, entity_kind FROM refs
                                   WHERE name=? AND line > 0""", nm):
                if ek in LOCAL_KINDS: continue
                c = at(rf, rl)
                if c in members: shared.setdefault(c, set()).add(nm)
    for t in tids:                                            # 329 — kept because a member declared outside the
        for (c, _n, _k) in by_tid.get(t, ()):                 #       type's own span is not `inside_target`
            if _k in NON_CALLABLE_KINDS: continue             # callable_member(t,c): k != field/const/enum/variable
            if c in inside: continue
            if c in shared:
                for nm in sorted(shared[c]):
                    rows.append((c, 'uses', f'a sibling of the same type, using the same field {nm}',
                                 'alongside', '', 0))
            else:
                rows.append((c, 'uses', 'a sibling of the same type', 'alongside', '', 0))
    sib = {r[0] for r in rows}
    for t in tids:
        _o, f = disp_of.get(t, (None, None))
        if not f: continue
        for c, _t2 in _same_file_members(q, t, f):
            if c not in inside and c not in sib:
                rows.append((c, 'uses', 'declared in the same file', 'alongside', '', 0))
    return rows


_REEXPORTS = {}
REEXPORT_NAMED = re.compile(r'\s*export\s*(type\s*)?\{([^}]*)\}\s*from\s')
REEXPORT_STAR = re.compile(r'\s*export\s*\*\s*from\s')
REEXPORT_STAR_SPEC = re.compile(r'\s*export\s*\*\s*from\s*([\'"])([^\'"]+)\1')
MODULE_EXT = re.compile(r'\.(ts|tsx|js|jsx|mjs|cjs)$')
SPEC_EXT = ('', '.ts', '.tsx', '.d.ts', '.js', '.jsx', '.mjs', '.cjs',
            '/index.ts', '/index.tsx', '/index.d.ts', '/index.js', '/index.jsx', '/index.mjs', '/index.cjs')


def _jsonc(text):
    """a tsconfig as JSON: comments and trailing commas dropped, outside strings only (`"@/*"` is not a comment)."""
    out = []; i = 0; n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"': j += 2 if text[j] == '\\' else 1
            out.append(text[i:j + 1]); i = j + 1
        elif text.startswith('//', i):
            while i < n and text[i] != '\n': i += 1
        elif text.startswith('/*', i):
            e = text.find('*/', i + 2); i = n if e < 0 else e + 2
        else:
            out.append(ch); i += 1
    try: return json.loads(re.sub(r',(\s*[}\]])', r'\1', ''.join(out)))
    except ValueError: return {}


def _ts_paths(f, lines, cache):
    """the nearest tsconfig.json above file f -> (its directory, baseUrl, paths); `extends` is not followed."""
    d = os.path.dirname(f)
    while True:
        if d not in cache:
            cfg = os.path.join(d, 'tsconfig.json') if d else 'tsconfig.json'
            text = '\n'.join(lines(cfg) or [])
            cache[d] = (_jsonc(text).get('compilerOptions') or {}) if text.strip() else None
        opts = cache[d]
        if opts is not None:
            return d, opts.get('baseUrl'), opts.get('paths') or {}
        if not d: return '', None, {}
        d = os.path.dirname(d)


def resolve_module(f, spec, files, lines, cache):
    """the repository file a module specifier written in f names, or None (a package, or nothing indexed).
    Relative first; otherwise the nearest tsconfig's `paths` and `baseUrl`. A TypeScript ESM import spells the
    compiled name (`./x.js` for x.ts), so that extension is also tried off."""
    j = lambda *p: os.path.normpath(os.path.join(*p)).replace(os.sep, '/')
    cands = []
    if spec.startswith('.'):
        cands.append(j(os.path.dirname(f) or '.', spec))
    elif lines is not None:
        cdir, base, paths = _ts_paths(f, lines, cache)
        root = j(cdir or '.', base) if base else (cdir or '.')
        for pat, subs in paths.items():
            if not isinstance(subs, list): continue
            if '*' in pat:
                pre, _, post = pat.partition('*')
                if not (spec.startswith(pre) and spec.endswith(post) and len(spec) >= len(pre) + len(post)): continue
                star = spec[len(pre):len(spec) - len(post)]
            elif spec != pat: continue
            else: star = ''
            cands += [j(root, s.replace('*', star)) for s in subs if isinstance(s, str)]
        if base: cands.append(j(root, spec))
    for c in cands:
        stems = [c] + ([c.rsplit('.', 1)[0]] if re.search(r'\.(js|jsx|mjs|cjs)$', c) else [])
        for s in stems:
            for e in SPEC_EXT:
                if s + e in files: return s + e
    return None


def barrel_lines(mod_of, code, lines=None, files=()):
    """the barrel lines of every module -> (reexport rows (c,n,f,l), export-* sources (f,l,src_file)).
    Shared by the exporter and the SQL port so the two read a barrel the same way. The specifier is read off
    the raw line (`code` blanks string literals); a `export *` whose source is not a file of this repository
    (a package, an alias no tsconfig maps) has no source row."""
    rex = []; star = []; files = set(files); cache = {}
    for f, mid in sorted(mod_of.items()):
        if not MODULE_EXT.search(f): continue
        raw = lines(f) if lines is not None else []
        for i, line in enumerate(code(f), 1):
            m = REEXPORT_NAMED.match(line)
            if m:
                for part in m.group(2).split(','):
                    w = re.findall(r'[A-Za-z_$][\w$]*', part)
                    if w: rex.append((mid, w[0], f, i))
            elif REEXPORT_STAR.match(line):
                rex.append((mid, '*', f, i))
                s = REEXPORT_STAR_SPEC.match(raw[i - 1]) if i <= len(raw) else None
                src = s and resolve_module(f, s.group(2), files, lines, cache)
                if src: star.append((f, i, src))
    return sorted(set(rex)), sorted(set(star))


def star_reach(star):
    """star_reach(f,l,df) — the files an `export *` at f:l re-exports, through every further `export *` on the way."""
    nxt = collections.defaultdict(set)
    for f, _l, s in star: nxt[f].add(s)
    out = {}
    for f, l, s in star:
        seen = {s}; todo = [s]
        while todo:
            for d in nxt.get(todo.pop(), ()):
                if d not in seen: seen.add(d); todo.append(d)
        out[(f, l)] = seen
    return out


def reexports(q, code, lines=None):
    """`reexport(c,n,f,l)` — a barrel: `export { alpha } from './core.js'`, and `export * from …` as the name `*`;
    with it `star_reach`, the modules each `export *` line re-exports (keyed (f,l)).

    The parser records no reference for that line, so the file that has to change in the same commit as a rename
    was invisible to every other relation. Read from the source per module, exactly as the exporter reads it —
    this was the second reason a bundle with any JS or TS module in it declined here.
    """
    key = (id(q), lines is not None)
    if key in _REEXPORTS: return _REEXPORTS[key]
    # `mod_of` the way the exporter builds it, which is not "every module row". It walks `g.sym`, and that is
    #   {r['id']: dict(r) for r in SELECT * WHERE method_id IS NOT NULL OR type_id IS NOT NULL}
    # — ONE row per id, the LAST, and only ids carrying a method or a type. A module row with neither is not in it
    # at all, so its file is never scanned. Reading every module row instead found two more barrels on one bundle
    # and put an `export *` row into every method target's answer that the rules do not have.
    one = {}
    for i, f, kind in q("SELECT id, file, kind FROM symbols "
                        "WHERE method_id IS NOT NULL OR type_id IS NOT NULL"):
        one[i] = (f, kind)
    mod_of = {}
    for i, (f, kind) in one.items():
        if kind == 'module' and f: mod_of.setdefault(f, i)
    rex, star = barrel_lines(mod_of, code, lines, {f for f, _k in one.values() if f})
    return _REEXPORTS.setdefault(key, (rex, star_reach(star)))


def reexport_rows(q, names, code, rel, decl_files=(), lines=None):
    """Rules 396-399 — the barrel lines that must change with a rename of the target.

    `decl_files` is given for a METHOD target only: rule 399 says that re-exporting the whole module a method is
    declared in is a dependency too, but only from a DIFFERENT file than the one that declares it, and only when
    that `export *` reaches the declaring file (star_reach) — not every `export *` in the repository.
    """
    if code is None: return []
    rows = []
    rex, reach = reexports(q, code, lines)
    for c, n, f, l in rex:
        if n in names:
            rows.append((c, 'uses', 're-exports it (a barrel: this line must change with a rename)', 'text',
                         rel(f) if f else '', l or 0))
        # `… decl_file(m,df), reexport(c,"*",f,l), star_reach(f,l,df), f != df` — m ranges over EVERY declaration
        # the query resolved to, so the row exists when SOME target is declared in a file this line re-exports, not
        # when all of them are. A target that resolves to many declarations (an anonymous callable) has one in the
        # barrel's own file often enough for the two readings to differ.
        elif n == '*' and ((set(decl_files) - {f}) & reach.get((f, l), set())):
            rows.append((c, 'uses', 're-exports the whole module it is declared in (export * — a rename changes '
                                    'what this file exports)', 'text', rel(f) if f else '', l or 0))
    return rows

def _target_fields(q, decls, tids, at):
    """`target_field(q,n)` — the fields of the target's own type that the target DECLARATIONS reference.

        target_field(q,n) :- is_target_decl(q,m), ref(m,n,_,ek,_,_), !local_kind(ek),
                             target_owner(q,t), member(t,_,n,k), (k="field" ; k="const")

    It is what tells a sibling that touches the same state as the target from one that merely sits beside it, and
    a kind with both an `is_target_decl` rule and a `target_owner` rule — a clinit — has it non-empty.
    """
    if not (decls and tids and at is not None and _has(q, 'refs')): return set()
    _memb, _od, _tf, _tid, by_tid = _members(q)
    own = {n for t in tids for (_c, n, k) in by_tid.get(t, ()) if k in ('field', 'const') and n}
    if not own: return set()
    spans = {}
    dph = ','.join('?' * len(decls))
    for f, ln, en in q(f"SELECT file, line, end_line FROM symbols WHERE id IN ({dph}) AND file IS NOT NULL", *decls):
        if ln: spans.setdefault(f, []).append((ln, en or ln))
    out = set()
    for f, sp in spans.items():
        for nm, rl, ek in q("SELECT name, line, entity_kind FROM refs WHERE file=? AND line > 0", f):
            if nm not in own or ek in LOCAL_KINDS: continue
            if any(ln <= rl <= en for ln, en in sp) and at(f, rl) in decls: out.add(nm)
    return out


def _declines_type(q, tids):
    """Kept as the one place a TYPE target can still be handed back, and it no longer fires.

    It used to stand in for the three relations the exporter reads from source text rather than from a table —
    `switch_over` (an enum), `reexport` (a barrel) and `gen` (what a decoration or a shape generates). All three
    are derived now, so nothing here declines. The hook stays because the next such relation will want it, and
    because "the rules run and the user gets the same output, a little slower" is the right failure mode.
    """
    return False


def _throws_catches(code, f, ln, en):
    """`throws_(m,e)` and `catches(m,e)` for ONE callable, read from its own text.

    Java records a throws clause with no line and (#760) mislabels switch arms, so the exporter reads both from
    the callable's source — the same source the [text] certainty already trusts — and these are the identical
    expressions. `code` hands back the file with comments and string literals blanked, so a name in a javadoc or
    a string is not a use.

    The exporter scans every symbol in the bundle once (6,402 rows on jackson) because the rules need the whole
    relation; a query needs it only for the target and the target's own callers, which is far less work.
    """
    L = code(f) if f else []
    a = ln or 0
    if not a or a > len(L): return set(), set()
    b = min(en or a, len(L))
    head = ' '.join(L[a - 1:min(b, a + 8)]).split('{')[0]
    thr = {e for m in re.finditer(r'\bthrows\s+([\w.,\s]+)', head)
           for e in re.findall(r'[A-Z][\w$]*', m.group(1))}
    body = '\n'.join(L[a - 1:b])
    cat = {x for e in re.findall(r'\bcatch\s*\(\s*(?:final\s+)?([\w.|\s]+?)\s+\w+\s*\)', body)
           for x in re.findall(r'[A-Z][\w$]*', e)}
    return thr, cat



def framework_why(mech, detail, conf):
    """the reason a `framework` direct row carries, exactly as dl/impact.dl writes it (#1509)"""
    return f"framework-mediated, not a call: {mech} via {detail} [{conf}]"


def _has_framework_hops(q, at=None, site_file=None):
    """True when this graph carries a hop the rules traverse and this port does not.

    Asked precisely rather than broadly, with the SAME join the rules make (ax_registration.key_edges, which
    applies both caps): a graph where every key is capped away has nothing for this to miss, and declining there
    would retire the SQL arm on every repository that contains an annotation with a string in it. The other two
    are cheap existence checks — a fixture injected by parameter name needs a conftest, and a rebinding decorator
    is a relation the engine fills or leaves empty.
    """
    try:
        import ax_registration
        if at is not None and ax_registration.key_edges(q, at, site_file): return True
        if ax_registration.filter_links(q): return True     # fw_edge "filter": a servlet filter a test's context holds
        # an HTTP router's chain (dl/impact.dl mw_applies / ctx_flow): direct rows the rules have and this port does not
        for t in ('ext_middleware_applies', 'ext_ctx_key_flow', 'ext_route_schema'):
            if _has(q, t) and q(f"SELECT 1 FROM {t} LIMIT 1"): return True
    except Exception:
        return True                               # cannot tell: decline, because answering smaller is the failure
    try:
        if _has(q, 'ext_decorated_name_target') and q("SELECT 1 FROM ext_decorated_name_target WHERE c0 <> c1 LIMIT 1"):
            return True
        # fw_edge "library callback": a library summarised to call a client member back (library-callbacks.dl)
        if _has(q, 'ext_lib_callback_edge') and q("SELECT 1 FROM ext_lib_callback_edge WHERE c0 <> c1 LIMIT 1"):
            return True
        if _has(q, 'symbols') and q("SELECT 1 FROM symbols WHERE file LIKE '%conftest.py' AND method_id IS NOT NULL LIMIT 1"):
            return True
        # a fixture injected by name anywhere, conftest or not: the rules credit it only to the tests that request
        # it (`injects` / `injected_fixture`), where this port's file-wide rule credits every test in its file (#1527)
        if _has(q, 'decorations') and q("SELECT 1 FROM decorations WHERE name = 'fixture' AND (file LIKE '%.py' OR file LIKE '%.pyi') LIMIT 1"):
            return True
    except Exception:
        return True
    return False

def _java_protocol(q, mids):
    """True when one of these Java methods is a member a library runs on the object (dl/impact.dl protocol_member)"""
    if not mids or not _has(q, 'symbols'): return False
    ph = ','.join('?' * len(mids))
    if q(f"SELECT 1 FROM symbols WHERE id IN ({ph}) AND file LIKE '%.java' AND name IN ('equals', 'hashCode', 'toString') LIMIT 1", *mids):
        return True
    return bool(_has(q, 'overrides') and q(f"""SELECT 1 FROM overrides o JOIN methods b ON b.id = o.method_id
                                             JOIN symbols s ON s.id = o.overriding_method_id
                                             WHERE o.overriding_method_id IN ({ph}) AND b.provenance = 'lib'
                                               AND s.file LIKE '%.java' LIMIT 1""", *mids))

def _reaches_init(q, depth):
    """True when the closure holds a Java initializer the rules hop on from (load_hop): a type reached as a caller, or a
    <clinit> / <init_block> callable"""
    if not depth or not _has(q, 'symbols'): return False
    ids = [m for m, d in depth.items() if d > 0 and m.startswith('TYPE_')]
    if ids and q("SELECT 1 FROM call_edges WHERE caller_id IN ({}) LIMIT 1".format(','.join('?' * len(ids))), *ids):
        return True
    ids = list(depth)
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        if q("SELECT 1 FROM symbols WHERE id IN ({}) AND name IN ('<clinit>', '<init_block>') AND file LIKE '%.java' LIMIT 1"
             .format(','.join('?' * len(part))), *part):
            return True
    return False

def _spawn_edges(q, lines, at):
    """fw_edge(a, b, "spawns") :- spawns_fact(a, b): a test that runs a script by its path (ax_spawn.py)"""
    if lines is None or at is None or not _has(q, 'symbols'): return []
    import ax_spawn
    mod_of = {}
    for i, f in q("SELECT id, file FROM symbols WHERE kind = 'module' AND file IS NOT NULL ORDER BY id"): mod_of.setdefault(f, i)
    tf = {r[0] for r in q("SELECT DISTINCT file FROM symbols WHERE is_test = 1 AND file IS NOT NULL")}
    return sorted({(c, m, 'spawns') for c, m, _f, _l in ax_spawn.links(tf, mod_of, lines, at) if c != m})

def solve_from_targets(q, T, QS, site_file=None, nonsource=(), code=None, at=None,
                       inside=(), textuse=(), importuse=(), lines=None, field_rows=None):
    """Return exactly what Impact.run() returns — {relation: [row…, query_id]} — or None to fall back.

    T is the target relation: (query_id, kind, symbol_id, extra). Only method targets are answered here; a
    config key, a field, a type or a decoration still goes to the rules, which carry their own ~20 cases.

    Every relation this does not derive is returned empty, which is what the rules return for a method target
    anyway: on sampled targets extbind, gen_fired, caller_handles, caller_unhandled, target_throws and
    inherited_test had no rows.
    """
    if not T or any(k not in SOLVE_KINDS for _, k, _, _ in T): return None
    tys = {s_ for _r, k, s_, _x in T if k == 'type'}
    flds = {s_ for _r, k, s_, _x in T if k == 'field'}
    ncs = {s_ for _r, k, s_, _x in T if k == 'newconst'}
    # a clinit or typeparam target reaches `direct_for_type` through its ':type' sub-query, so it declines on
    # exactly the tests that sub-query would
    subtys = {s_ for _r, k, s_, _x in T if k in ('clinit', 'typeparam')}
    if subtys and (at is None or code is None or _declines_type(q, sorted(subtys))): return None
    if (tys or flds) and at is None: return None
    if flds and lines is None: return None
    # `switch_over` is read from each callable's own text, so an enum target — or a field of one — needs the
    # source accessor
    if (ncs or tys or flds) and code is None: return None
    if any(k in ('param', 'var') for _r, k, _s, _x in T) and at is None: return None
    if tys and _declines_type(q, tys): return None
    if flds:
        # a FIELD reaches gen (245-249), switch_over (344) and reexport (396) through its owner type, so it
        # declines on exactly the same tests — `gen(t,"get")` is what turns a field into its generated accessors.
        owners = {r[0] for r in (field_rec(q, f_) for f_ in flds) if r and r[0]}
        if not owners or _declines_type(q, sorted(owners)): return None
    # TWO HOPS THE RULES HAVE AND THIS PORT DOES NOT, so it declines rather than answers differently. `fw_edge`
    # (a declaration registered under a string the caller writes, and a decorator that rebinds a name) and
    # `uses_fixture` (pytest injecting a conftest fixture by parameter name) both enter the upward closure in
    # dl/impact.dl, so on a graph that has either of them this side would return a SMALLER answer that looks like
    # an answer. Declining is not a bug being hidden: the rules are the default for `impact`, this arm is opt-in
    # (AXIOMCODE_SQL=1), and AXIOMCODE_SQL_STRICT=1 now reports the decline rather than a silent difference.
    # Porting both is the follow-up; the parity harness will show it as "not ported" until then.
    if _has_framework_hops(q, at, site_file): return None
    # a call site's file as the REPO sees it: Java bundles store absolute paths and the index's `paths` table maps
    # them. Without this the answer prints the machine's absolute path where the rules print src/main/java/…
    rel = site_file or (lambda x: x)
    out = {k: [] for k in ('contract', 'direct', 'direct_edge', 'seed', 'seed_byname', 'reach', 'reach_sure',
                           'parent_up', 'test_near', 'test_hit', 'test_stub', 'inherited_test', 'extbind', 'gen_fired',
                           'caller_handles', 'caller_unhandled', 'target_throws')}
    E = _edges(q) + _spawn_edges(q, lines, at); rev = _rev(E); gate = state_gate(q); sets = _test_sets(q, lines, rel); stubs = ax_edges.stub_sites(lambda s_, p_: q(s_, *p_))
    for qq in QS:
        # A query can carry SEVERAL target kinds at once: a name match that hits both a method and a field
        # resolves to both, and the rules simply union what each kind derives. Dispatch per kind and union here
        # too — testing `any(kind == 'type')` and taking one branch drops the other kind's rows entirely.
        mine = [(k, s_, x) for r, k, s_, x in T if r == qq]
        if not mine: continue
        # `target(q,k,s,x)`: a STRING target is written (q,"string","",value) — no symbol at all — so the ids and
        # the extras are kept apart rather than one standing in for the other.
        ids = sorted({s_ for _k, s_, _x in mine if s_})
        # a Java member a library runs (dl/impact.dl protocol_member: Object's equals / hashCode / toString, an
        # override of a library method) is reached through whoever constructs its type: not ported, so decline
        if _java_protocol(q, sorted({s_ for k_, s_, _x in mine if s_ and k_ == 'method'})): return None
        by_kind, extra = {}, {}
        for k, s_, x in mine:
            if s_: by_kind.setdefault(k, set()).add(s_)
            if x: extra.setdefault(k, set()).add(x)
        kinds = {k for k, _s, _x in mine}
        if not ids and not extra: continue
        ph = ','.join('?' * len(ids)) if ids else "''" 
        con, dr, seeds, de, byname = [], [], set(), [], []
        ins = {c for r, c in inside if r == qq}

        if 'method' in by_kind:
            mids = sorted(by_kind['method'])
            mph = ','.join('?' * len(mids))
            con += contract_for_method(q, mids)
            via = via_base_rows(q, lines, stubs, set(mids))
            d = direct_for_method(q, mids, code, rel, at, lines, via)
            # direct(q,c,"uses",…,"framework","",0) :- target(q,"method",m,_), framework(c,m,…) (#1509)
            if _has(q, 'ext_framework_edge'):
                d += [(c, 'uses', framework_why(mech, det, conf), 'framework', '', 0) for c, mech, det, conf in
                      sorted({tuple(r) for r in q(f"""SELECT c0, c2, c3, c4 FROM ext_framework_edge
                                      WHERE c1 IN ({mph}) AND c0 <> c1 AND c0 <> ''""", *mids)})]
            dr += d
            # seed_of(q,m) for a method target is the target and what the contract binds to it
            seeds |= set(mids) | {c for c, _ in con}
            de += q(f"""SELECT DISTINCT caller_id, callee_method_id FROM call_edges
                        WHERE callee_method_id IN ({mph}) AND callee_provenance='client'""", *mids)
            # direct_edge(q,c,e) :- target(q,"method",m,_), via_base(c,m,_,_,_,_,e), !is_target_decl(q,c)
            de += sorted({(c, e) for c, m, _w, _c, _f, _l, e in via[0] if m in set(mids) and c not in set(mids)})
            byname = sorted({c for c, _r, _w, cert, _f, _l in d if cert == 'by name' and not ax_registration.is_value_why(_w)
                             and _w != STUB_BYNAME_WHY and _w != ax_edges.LIBRARY_BYNAME_WHY} - seeds)

        if 'type' in by_kind:
            tids = sorted(by_kind['type'])
            tph = ','.join('?' * len(tids))
            # contract(q,s,"extends / implements it") :- extends(s,t) — the subtypes, which is the whole point of
            # asking about a type: a change to it is a change to everything that extends or implements it.
            tcon = sorted({(r[0], 'extends / implements it') for r in q(
                f"SELECT type_id FROM type_ancestors WHERE ancestor_type_id IN ({tph})", *tids)}) \
                if _has(q, 'type_ancestors') else []
            con += tcon
            d = direct_for_type(q, tids, at, ins, textuse, importuse, rel, code)
            # alongside, through target_owner(q,t) :- target(q,"type",t,_) — the type IS its own owner here
            d += _alongside_for_type(q, tids, ins)
            dr += d
            _memb, _od, _tf, _tid, by_tid = _members(q)
            mem = [(m, n, k) for t in tids for (m, n, k) in by_tid.get(t, ())]
            # seed_of: the type's own callable members (373), the type node itself (374), every non-alongside
            # direct row (376) and everything the contract binds (378)
            seeds |= (set(tids)
                      | {m for m, _n, k in mem if k in ('method', 'constructor', 'function', 'module')}
                      | {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}
                      | {c for c, _ in tcon})
            # direct_edge(q,c,m) :- tmember(q,m,_,_), calls(c,m,_,_,_)
            memids = [m for m, _n, _k in mem]
            if memids:
                de += q(f"""SELECT DISTINCT caller_id, callee_method_id FROM call_edges
                            WHERE callee_method_id IN ({','.join('?' * len(memids))})
                              AND callee_provenance='client'""", *memids)
        if 'field' in by_kind:
            fids = sorted(by_kind['field'])
            d, fde = direct_for_field(q, fids, at, code, lines, ins, rel)
            # mapper_param / bean_copy (dl/impact.dl): the caller read them from the text and hands the rows over
            d += list((field_rows or {}).get(qq, ()))
            # alongside, through target_owner(q,t) :- target(q,"field",fl,_), field(fl,t,_,_,_)
            ftypes = set()
            for f_ in fids:
                r = field_rec(q, f_)
                if r and r[0]: ftypes.add(r[0])
            fnames = {r[1] for r in (field_rec(q, f_) for f_ in fids) if r and r[1]}
            if ftypes:
                d += _alongside_for_type(q, sorted(ftypes), ins, fnames, at)
            # rule 344 — the same switches as rule 343, reached through the field's OWNER when that owner is an
            # enum: a constant is what a switch arm names, so its dependents are the switches over the enum.
            if code is not None and ftypes:
                eids = [t for (t,) in q("SELECT id FROM symbols WHERE kind='enum' AND id IN ({})".format(
                    ','.join('?' * len(ftypes))), *sorted(ftypes))]
                if eids:
                    esw = switch_over(q, eids, code)
                    for t in eids:
                        for c, arms in esw.get(t, ()):
                            if c in ins: continue
                            d.append((c, 'uses', f'switches over the enum ({arms} of its constants named)',
                                      'resolved', '', 0))
            dr += d
            de += fde
            # seed_of(q,t) :- target(q,"field",fl,_), field(fl,t,_,_,_)  (372), plus the generic rule 376:
            # every non-alongside direct row is a seed for a target kind that is not method/param/var
            seeds |= ftypes | {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}

        if 'decoration' in kinds:
            dids = sorted(by_kind.get('decoration', ()))
            d = direct_for_decoration(q, dids)
            dr += d
            # seed_of(q,m) :- target(q,"decoration",m,_)   (368), plus the generic rule 376 over the direct rows.
            # There is no target_owner for a decoration, so no `alongside` tier exists for it at all.
            seeds |= set(dids) | {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}

        if 'clinit' in kinds:
            # `target(q,"clinit",t,c)`: t is the TYPE in the symbol column and c — the callable that runs at
            # class-initialisation time — is in the EXTRA column, which is the opposite way round to every other
            # kind. Rules 315 and 367 both read the extra, so the seeds are the callables, not the type.
            ctids = sorted(by_kind.get('clinit', ()))
            cins = {c for r, c in inside if r == qq + ':type'}
            #   direct(q,c,role,cat(why," — first use runs the static initializer"),cert,f,l)
            #     :- target(qq,"type",t,_), qq = cat(q,":type"), direct(qq,c,role,why,cert,f,l)         (280)
            # Every row of the ':type' query, `alongside` included, reworded. That query is solved separately
            # under its own id — it is in QS — but it is solved AFTER this one, so the rows are derived here
            # rather than read back.
            td = direct_for_type(q, ctids, at, cins, textuse, importuse, rel, code) \
                + _alongside_for_type(q, ctids, cins)
            d = [(c, role, f'{why} — first use runs the static initializer', cert, f, l)
                 for c, role, why, cert, f, l in td]
            # …and the clinit query's OWN `alongside` tier, which is not reworded: rule 309 makes the type its
            # target_owner, and unlike a plain type target its members are NOT inside_target — `inside` here is
            # the clinit query's, not the ':type' one's. `!is_target_decl` is the extra column, the callables
            # that run at class-initialisation time.
            decls = set(extra.get('clinit', ()))
            d += _alongside_for_type(q, ctids, ins | decls,
                                     _target_fields(q, sorted(decls), ctids, at), at)
            # rule 187 — the injection leg, and unlike the type form (186) it carries no !inside_target guard
            inj = _injected(q)
            for t in ctids:
                for c, kind in sorted(inj.get(t, ())):
                    d.append((c, 'uses', f'receives it by dependency injection ({kind}) — the container hands '
                                         f'it over, no call site', 'resolved', '', 0))
            dr += d
            if _has(q, 'type_ancestors'):
                tph = ','.join('?' * len(ctids))
                con += sorted({(r[0], 'extends / implements it') for r in q(
                    f"SELECT type_id FROM type_ancestors WHERE ancestor_type_id IN ({tph})", *ctids)})
            # seed_of(q,m) :- target(q,"clinit",_,m)   (367) — the extra column — plus the generic rule 376
            seeds |= set(extra.get('clinit', ())) | {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}

        if 'typeparam' in kinds:
            tpids = sorted(by_kind.get('typeparam', ()))
            tpname = next(iter(extra.get('typeparam', ())), '')
            tpins = {c for r, c in inside if r == qq + ':type'}
            istype = {r[0] for r in q("SELECT id FROM symbols WHERE id IN ({}) AND type_id IS NOT NULL "
                                      "AND method_id IS NULL".format(','.join('?' * len(tpids))), *tpids)}
            d = [(c, 'uses', f'uses {x} in its body or signature', 'text', rel(f) if f else '', l or 0)
                 for c, x, f, l in textuse if x == tpname]                                             # 288
            owners = sorted(istype)
            if owners:
                td = direct_for_type(q, owners, at, tpins, textuse, importuse, rel, code) \
                    + _alongside_for_type(q, owners, tpins)
                # 289 keeps only the WEAK certainties of the `uses` rows; 290 takes every `produces` row
                for c, role, why, cert, f, l in td:
                    if role == 'uses' and cert in ('text', 'by name'):
                        d.append((c, role, f'{why} — the argument must satisfy {tpname}', cert, f, l))
                    elif role == 'produces':
                        d.append((c, role, f'{why} — the argument must satisfy {tpname}', cert, f, l))
            # 291 — a type parameter of a METHOD: its callers, whose arguments have to satisfy it
            mids = [t for t in tpids if t not in istype]
            if mids:
                mph = ','.join('?' * len(mids))
                for c, f, l in q(f"""SELECT e.caller_id, s.file_path, s.start_line
                                     FROM call_edges e LEFT JOIN call_sites s ON s.id=e.call_site_id
                                     WHERE e.callee_method_id IN ({mph}) AND e.callee_provenance='client'
                                     ORDER BY s.start_line""", *mids):
                    d.append((c, 'uses', f'calls it — its arguments must satisfy {tpname}', 'resolved',
                              f or '', l or 0))
                de += q(f"""SELECT DISTINCT caller_id, callee_method_id FROM call_edges
                            WHERE callee_method_id IN ({mph}) AND callee_provenance='client'""", *mids)
            dr += d
            if istype and _has(q, 'type_ancestors'):
                oph = ','.join('?' * len(owners))
                con += sorted({(r[0], 'extends / implements it') for r in q(
                    f"SELECT type_id FROM type_ancestors WHERE ancestor_type_id IN ({oph})", *owners)})
            # seed_of(q,t) (375) and the generic rule 376
            seeds |= set(tpids) | {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}

        if 'param' in kinds:
            pids = sorted(by_kind.get('param', ()))
            pph = ','.join('?' * len(pids))
            con += contract_for_param(q, pids)
            d = direct_for_param(q, pids)
            dr += d
            # seed_of(q,m) :- target(q,"param",m,_)   (363) — the generic rule 376 excludes param, so only the
            # target and what the contract binds are seeds. seed_byname is a METHOD rule and stays empty here.
            seeds |= set(pids) | {c for c, _ in con}
            de += q(f"""SELECT DISTINCT caller_id, callee_method_id FROM call_edges
                        WHERE callee_method_id IN ({pph}) AND callee_provenance='client'""", *pids)

        if 'var' in kinds:
            vids = sorted(by_kind.get('var', ()))
            vname = next(iter(extra.get('var', ())), '')
            d, closures = direct_for_var(q, vids, vname, at, rel, E)
            dr += d
            # seed_of(q,c) :- target(q,"var",m,_), edge(m,c,"defines")   (366) — the closures, never the method
            seeds |= closures

        if 'newconst' in kinds:
            nids = sorted(by_kind.get('newconst', ()))
            d, switchers = direct_for_newconst(q, nids, code, ins)
            # alongside, through target_owner(q,t) :- target(q,"newconst",t,_) — the enum IS its own owner here
            d += _alongside_for_type(q, nids, ins)
            dr += d
            # seed_of(q,t) (369), seed_of(q,c) :- switch_over(c,t,_) (370), plus the generic rule 376
            seeds |= set(nids) | switchers | {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}

        if 'config' in kinds:
            d, readers = direct_for_config(q, set(by_kind.get('config', ())), at, rel)
            dr += d
            # seed_of(q,m) :- target(q,"config",k,_), config(k,m,_)   (371), plus the generic rule 376
            seeds |= readers | {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}

        if 'string' in kinds:
            d = direct_for_string(q, extra.get('string', set()), at, rel)
            dr += d
            # seed_of(q,c) :- target(q,"string",_,_), direct(q,c,…,cert,…), cert != "alongside"   (403)
            seeds |= {c for c, _r, _w, cert, _f, _l in d if cert != 'alongside'}
        seeds = sorted(seeds)
        out['contract'] += [[c, why, qq] for c, why in con]
        # a Soufflé relation is a SET. Two call_edges rows for the same caller, member and site — different
        # tiers, or a site the engine recorded twice — collapse to one `direct` row there and to two here, and
        # the answer counts them: `sites: 2` where the rules say `sites: 1`. Deduped first-seen so the site
        # ordering the rows carry is untouched.
        _seen = set(); _dr = []
        for r in dr:
            if r in _seen: continue
            _seen.add(r); _dr.append(r)
        dr = _dr
        out['direct'] += [[c, role, why, cert, (rel(f) if f else ''), str(l), qq] for c, role, why, cert, f, l in dr]
        out['seed'] += [[m, qq] for m in seeds]
        # direct_edge is a SET too. The holds legs append one pair per CALL SITE, so a caller that builds the
        # same holder twice appeared twice — the duplicate check in the parity harness is what found it.
        _sde = set(); _de = []
        for c, m in de:
            if (c, m) in _sde: continue
            _sde.add((c, m)); _de.append((c, m))
        out['direct_edge'] += [[c, m, qq] for c, m in _de]
        out['seed_byname'] += [[c, qq] for c in byname]
        depth = reach_from(rev, seeds, byname, gate=gate)
        # the `at load` hop (dl/impact.dl load_hop) is not ported: a closure that arrives at a Java type as a caller
        # (a field initializer) or at a <clinit> / <init_block> goes on to the type's users there, so decline
        if _reaches_init(q, depth): return None
        out['reach'] += [[m, str(d), qq] for m, d in depth.items()]
        # reach_sure: the same closure from the seeds that are an exact edge only — a seed reached ONLY through a
        # by-name / text / one-of-a-set dependent is weak, and the answer says how much of itself rests on those
        strong = {c for c, _r, _w, cert, _f, _l in dr if cert in ('resolved', 'in scope')}
        weak = {c for c, _r, _w, cert, _f, _l in dr if cert in ('by name', 'text', 'one of a set')} - strong
        out['reach_sure'] += [[m, qq] for m in reach_from(rev, [m for m in seeds if m not in weak])]
        out['parent_up'] += [[a, b, t, qq] for a, b, t in parent_up(E, depth)]
        # a Soufflé relation comes out of `.output` in its own B-tree order, which for test_hit(q,m,d,via) is
        # lexicographic on (q,m,d,via) with d NUMERIC. `hits` is a set, so without this the row order is not even
        # stable between two runs of the same query, and the answer's test list came out shuffled against the
        # rules' — same set, different order, which a byte comparison calls a disagreement.
        hits = sorted(tests_reaching(q, depth, sets, every=True), key=lambda r: (r[0], r[1], r[2]))
        out['test_hit'] += [[m, str(d), via, qq] for m, d, via in hits]
        out['inherited_test'] += [[s_, m, str(d), qq] for s_, m, d in inherited_tests(q, hits)]
        out['test_stub'] += [[m, qq] for m in stub_tests(q, depth, sets, stubs, rev=rev)]
        # gen_fired(q,d,why) — WHICH decoration or shape made the generated rules apply, so the answer can say
        # why it believes in members that have no declaration.
        #   143 type · 144 clinit · 145 field (through its owner) · 146 method (through its owner)
        if code is not None:
            gtids = set(by_kind.get('type', ())) | set(by_kind.get('clinit', ()))
            for f_ in by_kind.get('field', ()):
                r_ = field_rec(q, f_)
                if r_ and r_[0]: gtids.add(r_[0])
            if 'method' in by_kind:
                _i, owner_disp, _tf, tid_of, _bt = _members(q)
                mph = ','.join('?' * len(by_kind['method']))
                for (o,) in q(f"SELECT owner FROM symbols WHERE id IN ({mph})", *sorted(by_kind['method'])):
                    d_ = owner_disp(o) if o else None
                    if d_ and tid_of.get(d_): gtids.add(tid_of[d_])
            if gtids:
                _g, srcs = gen_of(q, sorted(gtids), code)
                for _t, pairs in sorted(srcs.items()):
                    for d_, why_ in pairs: out['gen_fired'].append([d_, why_, qq])

        # extbind: the target's name written in a NON-SOURCE file — an XSD, a template, a config. Nothing in the
        # graph carries these; run() regex-scans the tree for them and hands the hits over.
        #   extbind(q,f,l,n,"names the method")         :- target(q,"method",m,_), named(n,m),      nonsource(n,f,l)
        #   extbind(q,f,l,n,"names the method in full") :- target(q,"method",m,_), qual_name(m,n),  nonsource(n,f,l)
        if nonsource:
            #   method: extbind(…,"names the method")      :- named(n,m), nonsource(n,f,l)
            #           extbind(…,"names the method in full") :- qual_name(m,n), nonsource(n,f,l)
            #   type:   the same pair over typ(t,n,_) and the type's qualified name
            # Built per KIND, not once over every id: a query carrying both a method and a type would otherwise
            # word one of them after the other.
            simple, full = {}, {}
            for kind, kids in (('method', by_kind.get('method')), ('type', by_kind.get('type')),
                               ('field', by_kind.get('field'))):
                if not kids: continue
                kph = ','.join('?' * len(kids)); kl = sorted(kids)
                if kind == 'field':
                    # extbind(…,"names the field") :- field(fl,_,n,_,_), nonsource(n,f,l) — no "in full" form
                    for f_ in kl:
                        r = field_rec(q, f_)
                        if r and r[1]: simple.setdefault(r[1], 'field')
                    continue
                for (n,) in q(f"SELECT name FROM symbols WHERE id IN ({kph})", *kl):
                    if n: simple.setdefault(n, kind)
                if kind == 'method':
                    # `qual_name(m,n)` for a METHOD is the DISPLAY (`SequenceWriter.writeAll`), not the fully
                    # qualified name — that is what the exporter appends, and what a CREDITS file or an XSD writes.
                    for (d,) in q(f"SELECT display FROM symbols WHERE id IN ({kph})", *kl):
                        if d: full.setdefault(d, kind)
                else:
                    # for a TYPE it is both the qualified name and the display, where either differs from the name
                    for qn, d, n in q(f"SELECT qualified_name, display, name FROM symbols WHERE id IN ({kph})", *kl):
                        for x in (qn, d):
                            if x and x != n: full.setdefault(x, kind)
            #   config: extbind(…,"defines or overrides the key") :- nonsource(n,f,l), n = k   (473)
            ckeys = by_kind.get('config') or set()
            for n, f, l in nonsource:
                if n in ckeys: out['extbind'].append([f, str(l), n, 'defines or overrides the key', qq])
                elif n in simple: out['extbind'].append([f, str(l), n, f'names the {simple[n]}', qq])
                elif n in full: out['extbind'].append([f, str(l), n, f'names the {full[n]} in full', qq])
        # ── the throws contract ────────────────────────────────────────────────────────────────────────────
        #   target_throws(q,e)      :- target(q,"method",m,_), throws_(m,e)
        #   caller_handles(q,c,e)   :- throws_(m,e), calls(c,m,_,_,_), (throws_(c,e) ; catches(c,e))
        #   caller_unhandled(q,c,e) :- throws_(m,e), calls(c,m,_,_,_), !caller_handles(q,c,e)
        # Only the human-readable output prints this, never --json, so a parity harness that compares --json
        # cannot see it missing — it was empty here while the rules gave 2 and 22 rows on the first method that
        # declares a `throws` at all.
        if code is not None and 'method' in kinds:
            tthrows = set()
            for f, ln, en in q(f"SELECT file, line, end_line FROM symbols WHERE id IN ({ph})", *ids):
                tthrows |= _throws_catches(code, f, ln, en)[0]
            out['target_throws'] += [[e, qq] for e in sorted(tthrows)]
            if tthrows:
                callers = sorted({c for (c,) in q(
                    f"""SELECT DISTINCT caller_id FROM call_edges
                         WHERE callee_method_id IN ({ph}) AND callee_provenance='client'""", *ids)})
                cph = ','.join('?' * len(callers)) if callers else "''"
                span = {r[0]: (r[1], r[2], r[3]) for r in q(
                    f"SELECT id, file, line, end_line FROM symbols WHERE id IN ({cph})", *callers)} if callers else {}
                for c in callers:
                    f, ln, en = span.get(c, (None, None, None))
                    ct, cc = _throws_catches(code, f, ln, en)
                    for e in sorted(tthrows):
                        if e in ct or e in cc: out['caller_handles'].append([c, e, qq])
                        else: out['caller_unhandled'].append([c, e, qq])
        th = tests_reaching(q, depth, sets)
        out['test_near'] += [[m, str(d), qq] for m, (d, _v) in sorted(th.items(), key=lambda r: (r[0], r[1][0]))]
    out['_targets'] = QS
    return out


# ── path.dl / path-opt.dl / path-every.dl, in SQL ────────────────────────────────────────────────────────────
# Same three answers, same shape as run_dl() returns, with no .facts written and no Soufflé process. The closures
# are walked a LEVEL at a time against an indexed in-memory table, never a query per node: one statement per hop
# (chunked only because SQLite caps host variables), and `parent` is a single set-based join, not a lookup per
# reached method. `dist` is the MINIMUM hop count a node is found at, which is why this is a level walk and not one
# recursive CTE — a CTE that UNIONs on (id, depth) keeps every depth and then needs a second pass to take the min.
PATH_DDL = """
CREATE TABLE edge(a TEXT, b TEXT, t TEXT);
CREATE TABLE src(q TEXT, m TEXT);
CREATE TABLE dst(q TEXT, m TEXT);
CREATE TABLE byname(c TEXT, n TEXT);
CREATE TABLE named(n TEXT, m TEXT);
"""
PATH_IDX = """
CREATE INDEX e_a ON edge(a); CREATE INDEX e_b ON edge(b);
CREATE INDEX s_q ON src(q); CREATE INDEX d_q ON dst(q);
CREATE INDEX bn_c ON byname(c); CREATE INDEX nm_n ON named(n);
"""
CHUNK = 400


def _level_walk(cur, seeds, table, cap):
    """{node: shortest hop count} from seeds, following `table` forward (a->b). One query per hop."""
    depth = {m: 0 for m in seeds}
    frontier, d = list(depth), 0
    while frontier and d < cap:
        nxt = []
        for i in range(0, len(frontier), CHUNK):
            chunk = frontier[i:i + CHUNK]
            ph = ','.join('?' * len(chunk))
            for (b,) in cur.execute(f"SELECT DISTINCT b FROM {table} WHERE a IN ({ph})", chunk):
                if b not in depth: depth[b] = d + 1; nxt.append(b)
        frontier = nxt; d += 1
    return depth


def _level_walk_up(cur, seeds, table, cap):
    """the same walk backwards (b->a): everything that reaches a seed, at its shortest hop count."""
    depth = {m: 0 for m in seeds}
    frontier, d = list(depth), 0
    while frontier and d < cap:
        nxt = []
        for i in range(0, len(frontier), CHUNK):
            chunk = frontier[i:i + CHUNK]
            ph = ','.join('?' * len(chunk))
            for (a,) in cur.execute(f"SELECT DISTINCT a FROM {table} WHERE b IN ({ph})", chunk):
                if a not in depth: depth[a] = d + 1; nxt.append(a)
        frontier = nxt; d += 1
    return depth


def _parent_rows(cur, dist, table):
    """parent(b,a,t) :- dist(b,d), d>0, dist(a,d-1), edge(a,b,t) — one join over a temp table, not a query per node."""
    cur.execute("DROP TABLE IF EXISTS _d"); cur.execute("CREATE TEMP TABLE _d(m TEXT PRIMARY KEY, d INT)")
    cur.executemany("INSERT OR REPLACE INTO _d VALUES(?,?)", list(dist.items()))
    cur.execute("CREATE INDEX IF NOT EXISTS _d_d ON _d(d)")
    return [(b, a, t) for b, a, t in cur.execute(
        f"SELECT DISTINCT db.m, da.m, e.t FROM _d db JOIN {table} e ON e.b = db.m JOIN _d da ON da.m = e.a AND da.d = db.d - 1 WHERE db.d > 0")]


def solve_path(rows, queries, every=False, opt=False, cap=MAX_HOP):
    """rows: {'edge': [(a,b,t)…], 'byname': [(c,n)…], 'named': [(n,m)…]}. queries: {q: (src_ids, dst_ids)}.
    Returns exactly what run_dl() returns, so the driver cannot tell which engine answered."""
    con = sqlite3.connect(':memory:'); cur = con.cursor()
    cur.executescript(PATH_DDL)
    cur.executemany("INSERT INTO edge VALUES(?,?,?)", rows.get('edge', ()))
    if opt:
        cur.executemany("INSERT INTO byname VALUES(?,?)", rows.get('byname', ()))
        cur.executemany("INSERT INTO named VALUES(?,?)", rows.get('named', ()))
    # only the indices this question needs. On a 107k-edge bundle each one is a measurable share of a query that
    # Soufflé answers in a third of a second, and a single-endpoint query uses exactly one direction.
    need_fwd = any(s for s, _ in queries.values()) or every
    need_up = any(d for _, d in queries.values()) or every
    if need_fwd: cur.execute("CREATE INDEX e_a ON edge(a)")
    if need_up: cur.execute("CREATE INDEX e_b ON edge(b)")
    if opt:
        cur.execute("CREATE INDEX bn_c ON byname(c)"); cur.execute("CREATE INDEX nm_n ON named(n)")
    if opt:
        # edge_opt(a,b,t) :- edge(a,b,t).  edge_opt(c,m,"by-name") :- byname(c,n), named(n,m).
        cur.execute("CREATE TABLE edge_opt(a TEXT, b TEXT, t TEXT)")
        cur.execute("INSERT INTO edge_opt SELECT a, b, t FROM edge")
        cur.execute("INSERT INTO edge_opt SELECT DISTINCT b.c, n.m, 'by-name' FROM byname b JOIN named n ON n.n = b.n")
        rej = list(rows.get('rejected_edge', ()))                 # leads an asserted-links rejection takes out (ax_links.py)
        if rej:
            cur.execute("CREATE TEMP TABLE rejected_edge(c TEXT, m TEXT)"); cur.executemany("INSERT INTO rejected_edge VALUES(?,?)", rej)
            cur.execute("DELETE FROM edge_opt WHERE t = 'by-name' AND EXISTS (SELECT 1 FROM rejected_edge r WHERE r.c = edge_opt.a AND r.m = edge_opt.b)")
        cur.execute("CREATE INDEX eo_a ON edge_opt(a)"); cur.execute("CREATE INDEX eo_b ON edge_opt(b)")
    out = {n: collections.defaultdict(list) for n in ('hit', 'parent', 'hit_opt', 'parent_opt', 'between_edge', 'dist_up', 'dist')}
    for q, (s, d) in queries.items():
        s, dset = list(s), set(d)
        fwd = _level_walk(cur, s, 'edge', cap) if s else {}
        out['dist'][q] = [(m, str(x)) for m, x in fwd.items()]
        out['hit'][q] = [(m, str(fwd[m])) for m in dset if m in fwd]
        if out['hit'][q]: out['parent'][q] = _parent_rows(cur, fwd, 'edge')
        up = _level_walk_up(cur, list(dset), 'edge', cap) if dset else {}
        out['dist_up'][q] = [(m, str(x)) for m, x in up.items()]
        if opt and s:
            fo = _level_walk(cur, s, 'edge_opt', cap)
            out['hit_opt'][q] = [(m, str(fo[m])) for m in dset if m in fo]
            if out['hit_opt'][q]: out['parent_opt'][q] = _parent_rows(cur, fo, 'edge_opt')
        if every:
            # between(m) :- fwd(m), bwd(m) — both closures uncapped, as the rules are, then the edges among them
            f_all = _level_walk(cur, s, 'edge', 10 ** 9)
            b_all = _level_walk_up(cur, list(dset), 'edge', 10 ** 9)
            btw = f_all.keys() & b_all.keys()
            cur.execute("DROP TABLE IF EXISTS _b"); cur.execute("CREATE TEMP TABLE _b(m TEXT PRIMARY KEY)")
            cur.executemany("INSERT OR REPLACE INTO _b VALUES(?)", [(m,) for m in btw])
            out['between_edge'][q] = [(a, b, t) for a, b, t in cur.execute(
                "SELECT DISTINCT e.a, e.b, e.t FROM edge e JOIN _b x ON x.m = e.a JOIN _b y ON y.m = e.b")]
    con.close()
    return out
