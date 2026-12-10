"""Enterprise memberships, flat teams and account-bound workbench sessions."""
import hashlib
import json
import secrets
import sqlite3

from org_access import fail

CORPORATE = "@enterprise"
POSITION_LEVEL = {"chair": 5, "board_director": 4, "general_manager": 3, "team_lead": 2, "team_member": 1}
OFFICERS = {"chair", "board_director", "general_manager"}
TEAM_POSITIONS = {"team_lead", "team_member"}
ACTIONS = {"enterprise-login", "enterprise-logout", "enterprise-team", "enterprise-scope",
           "enterprise-assign", "enterprise-unassign"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS enterprises(team TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS enterprise_units(team TEXT,unit TEXT,PRIMARY KEY(team,unit),
 FOREIGN KEY(team) REFERENCES enterprises(team));
CREATE TABLE IF NOT EXISTS enterprise_scopes(team TEXT,scope TEXT,unit TEXT NOT NULL,PRIMARY KEY(team,scope),
 FOREIGN KEY(team,unit) REFERENCES enterprise_units(team,unit));
CREATE TABLE IF NOT EXISTS enterprise_seats(team TEXT,member TEXT,position TEXT NOT NULL,unit TEXT,
 PRIMARY KEY(team,member),FOREIGN KEY(team,member) REFERENCES members(team,member),
 FOREIGN KEY(team,unit) REFERENCES enterprise_units(team,unit));
CREATE UNIQUE INDEX IF NOT EXISTS one_officer ON enterprise_seats(team,position)
 WHERE position IN ('chair','general_manager');
CREATE UNIQUE INDEX IF NOT EXISTS one_lead ON enterprise_seats(team,unit) WHERE position='team_lead';
CREATE TABLE IF NOT EXISTS enterprise_credentials(team TEXT,member TEXT,credential TEXT NOT NULL,
 PRIMARY KEY(team,member),FOREIGN KEY(team,member) REFERENCES members(team,member));
CREATE TABLE IF NOT EXISTS enterprise_identities(issuer TEXT,subject TEXT,team TEXT,member TEXT,
 PRIMARY KEY(issuer,subject,team),FOREIGN KEY(team,member) REFERENCES members(team,member));
CREATE TABLE IF NOT EXISTS enterprise_sessions(secret TEXT PRIMARY KEY,team TEXT,member TEXT,
 epoch TEXT NOT NULL,expires INTEGER NOT NULL,FOREIGN KEY(team,member) REFERENCES members(team,member));
"""


def fields(data, *names):
    from org_rules import clean
    if set(data) != set(names):
        fail(400, "Unexpected enterprise operation fields")
    return {key: clean(value, key) if key != "unit" or value != "" else ""
            for key, value in data.items()}


def managed(db, team):
    return bool(db.execute("SELECT 1 FROM enterprises WHERE team=?", (team,)).fetchone())


def seat(db, team, member):
    return db.execute("SELECT position,unit FROM enterprise_seats WHERE team=? AND member=?",
                      (team, member)).fetchone()


def set_seat(db, team, member, position, unit):
    key = (team, member)
    actor = db.execute("SELECT token FROM members WHERE team=? AND member=? AND role!='agent'", key).fetchone()
    if not actor or (position and not actor[0]):
        fail(404, "Active human account required")
    if actor[0]:
        db.execute("INSERT OR IGNORE INTO enterprise_credentials VALUES(?,?,?)", (*key, actor[0]))
    db.execute("DELETE FROM enterprise_seats WHERE team=? AND member=?", key)
    if position:
        try:
            db.execute("INSERT INTO enterprise_seats VALUES(?,?,?,?)", (*key, position, unit))
        except sqlite3.IntegrityError:
            fail(409, "This office already has an incumbent")
    role = "reviewer" if position in {"team_lead", "board_director", "general_manager"} else "member"
    # Job and lease authorization already uses members.token as a revocation epoch.
    db.execute("UPDATE members SET role=?,token=CASE WHEN token IS NULL THEN NULL ELSE ? END WHERE team=? AND member=?",
               (role, secrets.token_hex(32), *key))
    db.execute("DELETE FROM enterprise_sessions WHERE team=? AND member=?", key)


def create(db, data):
    from org_rules import audit
    p = fields(data, "team", "chair")
    team, chair = p["team"], p["chair"]
    if managed(db, team):
        fail(409, "Enterprise already exists")
    db.execute("INSERT INTO enterprises VALUES(?)", (team,))
    db.execute("DELETE FROM enterprise_sessions WHERE team=?", (team,))
    db.execute("INSERT INTO enterprise_identities SELECT * FROM org_identities WHERE team=?", (team,))
    db.execute("DELETE FROM org_identities WHERE team=?", (team,))
    set_seat(db, team, chair, "chair", None)
    audit(db, team, "[host]", "enterprise-create", detail=chair)
    return {"enterprise": team, "chair": chair}


def scope_allowed(db, team, member, scope, mode):
    who = seat(db, team, member)
    if not who:
        return False
    position, unit = who
    if scope == CORPORATE:
        if mode == "review":
            return position == "board_director"
        return mode == "read" or position in OFFICERS
    binding = db.execute("SELECT unit FROM enterprise_scopes WHERE team=? AND scope=?", (team, scope)).fetchone()
    if not binding:
        return False
    if position in {"chair", "board_director"}:
        return mode == "read"
    if position == "general_manager":
        return True
    return unit == binding[0] and (mode != "review" or position == "team_lead")


def can_assign(actor, position, unit):
    if actor["position"] == "chair":
        return position in {"board_director", "general_manager"}
    if actor["position"] == "general_manager":
        return position in TEAM_POSITIONS
    return actor["position"] == "team_lead" and position == "team_member" and actor["unit"] == unit


def manage(db, team, member, action, data):
    from org_rules import audit
    who = seat(db, team, member)
    if not who:
        fail(403, "Current enterprise appointment required")
    if action in {"enterprise-team", "enterprise-scope"}:
        if who["position"] != "general_manager":
            fail(403, "General manager required")
        creating = action == "enterprise-team"
        p = fields(data, "unit") if creating else fields(data, "unit", "scope")
        unit = p["unit"]
        scope = unit if creating else p["scope"]
        if not unit or CORPORATE in (scope, unit):
            fail(400, "Choose a team and scope outside enterprise governance")
        if not creating and not db.execute("SELECT 1 FROM enterprise_units WHERE team=? AND unit=?", (team, unit)).fetchone():
            fail(404, "Unknown team")
        try:
            if creating:
                db.execute("INSERT INTO enterprise_units VALUES(?,?)", (team, unit))
            db.execute("INSERT INTO enterprise_scopes VALUES(?,?,?)", (team, scope, unit))
        except sqlite3.IntegrityError:
            fail(409, "Team or scope is already assigned")
    else:
        assigning = action == "enterprise-assign"
        p = fields(data, "account", "position", "unit") if assigning else fields(data, "account")
        account = p["account"]
        current = seat(db, team, account)
        if account == member or (current and not can_assign(who, *current)):
            fail(403, "Outside appointment authority")
        if assigning:
            position, unit = p["position"], p["unit"] or None
            if not can_assign(who, position, unit):
                fail(403, "Outside appointment authority")
            if bool(unit) != (position in TEAM_POSITIONS):
                fail(400, "Team appointments require one team")
            if unit and not db.execute("SELECT 1 FROM enterprise_units WHERE team=? AND unit=?", (team, unit)).fetchone():
                fail(404, "Unknown team")
            if current and tuple(current) == (position, unit):
                return {"updated": False}
            set_seat(db, team, account, position, unit)
        else:
            if not current:
                fail(404, "No current appointment")
            set_seat(db, team, account, None, None)
    audit(db, team, member, action, detail=json.dumps(p, ensure_ascii=False))
    return {"updated": True}


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def invalid():
    fail(401, "Invalid or revoked member token")


def login(db, token, data, external):
    p = fields(data, "enterprise", "account")
    key = (p["enterprise"], p["account"])
    user = db.execute("""SELECT m.role,m.token,coalesce(c.credential,m.token) AS credential
        FROM members m LEFT JOIN enterprise_credentials c USING(team,member)
        WHERE m.team=? AND m.member=? AND m.token IS NOT NULL""", key).fetchone()
    if not user or (managed(db, key[0]) and not seat(db, *key)):
        invalid()
    if external:
        if not bound_identity(db, key, external):
            invalid()
    elif not secrets.compare_digest(digest(token), user["credential"]):
        invalid()
    if user["role"] == "agent":
        fail(403, "Human account required for workbench login")
    session = "session." + secrets.token_urlsafe(32)
    if external:
        # The client carries its upstream token. The ledger stores only a digest.
        session = "sso." + secrets.token_urlsafe(32) + "." + token[5:]
    db.execute("DELETE FROM enterprise_sessions WHERE expires<=unixepoch()")
    db.execute("INSERT INTO enterprise_sessions VALUES(?,?,?,?,unixepoch()+28800)",
               (digest(session), *key, user["token"]))
    return {"enterprise": key[0], "account": key[1], "token": session}


def identity_table(db, team):
    return "enterprise_identities" if managed(db, team) else "org_identities"


def bound_identity(db, key, external):
    table = identity_table(db, key[0])
    return db.execute(f"SELECT 1 FROM {table} WHERE team=? AND member=? AND issuer=? AND subject=?",
                      (*key, *external)).fetchone()


def resolve_session(db, token):
    item = db.execute("""SELECT m.team,m.member,m.role FROM enterprise_sessions s
        JOIN members m USING(team,member) WHERE s.secret=? AND s.epoch=m.token AND s.expires>unixepoch()""",
                      (digest(token),)).fetchone()
    if not item or (managed(db, item["team"]) and not seat(db, item["team"], item["member"])):
        invalid()
    if token.startswith("sso."):
        from org_access import introspect
        if not bound_identity(db, (item["team"], item["member"]), introspect(token.split(".", 2)[2])):
            invalid()
    return tuple(item)


def logout(db, token, data):
    fields(data)
    db.execute("DELETE FROM enterprise_sessions WHERE secret=?", (digest(token),))
    return {"signed_out": True}


def profile(db, team, member):
    import org_access
    who = seat(db, team, member)
    if not who:
        return {}
    scopes = [CORPORATE, *(r[0] for r in db.execute(
        "SELECT scope FROM enterprise_scopes WHERE team=? ORDER BY scope", (team,)))]
    rights = {}
    for scope in scopes:
        modes = [mode for mode in ("read", "write", "review")
                 if org_access.allowed(db, team, member, scope, mode)]
        if modes:
            rights[scope] = modes
    result = {"enterprise": team, **dict(who), "level": POSITION_LEVEL[who["position"]], "permissions": rights}
    if who["position"] in {"chair", "general_manager", "team_lead"}:
        result["roster"] = [
            dict(row) for row in db.execute("""SELECT member,position,unit FROM enterprise_seats
                WHERE team=? ORDER BY unit,member""", (team,))
            if can_assign(who, row["position"], row["unit"])
        ]
        result["units"] = [r[0] for r in db.execute(
            "SELECT unit FROM enterprise_units WHERE team=? ORDER BY unit", (team,))
            if who["position"] == "general_manager" or r[0] == who["unit"]]
    return result
