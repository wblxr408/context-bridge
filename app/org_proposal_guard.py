"""The registry requires original evidence and evaluated cases for each new proposal."""
import json

SCHEMA="""
CREATE TABLE IF NOT EXISTS org_legacy_versions(team TEXT,rule TEXT,version INTEGER,
 PRIMARY KEY(team,rule,version), FOREIGN KEY(team,rule,version) REFERENCES rules(team,rule,version));
CREATE TABLE IF NOT EXISTS org_rehearsal_scopes(team TEXT,scope TEXT,reason TEXT NOT NULL,
 PRIMARY KEY(team,scope));
"""
MESSAGE='提交审核需要原文、适用案例和范围外案例。请使用工作台的带案例简表（propose-reviewed）或提案与依据（knowledge_propose）。'


def snapshot(db):
    # Called inside the existing BEGIN IMMEDIATE upgrade transaction on every open.
    if db.execute("SELECT 1 FROM lineage_upgrades WHERE name='versioned-proposal-evidence-v1'").fetchone():
        return
    db.execute("""INSERT INTO org_legacy_versions SELECT r.team,r.rule,r.version FROM rules r
               WHERE NOT EXISTS(SELECT 1 FROM kn_bundles b WHERE b.team=r.team AND b.rule=r.rule AND b.version=r.version)""")
    db.execute("INSERT INTO lineage_upgrades VALUES('versioned-proposal-evidence-v1')")


def configure_rehearsal(db,team,scope,reason):
    from org_rules import RegistryError,audit,clean
    team,scope,reason=clean(team,'team'),clean(scope,'scope'),clean(reason,'reason',1024)
    if not db.execute('SELECT 1 FROM org_rehearsal_scopes').fetchone():
        # A host can designate an unused file only. Neither a live nor historical ledger
        # can be converted to a practice ledger by rotating or revoking its members.
        if any(db.execute('SELECT 1 FROM '+t+' LIMIT 1').fetchone() for t in ('members','rules','events','org_projects','wf_bindings')):
            raise RegistryError(409,'Use a new, isolated rehearsal database before enrolling members or configuring projects')
    added=db.execute('INSERT OR IGNORE INTO org_rehearsal_scopes VALUES(?,?,?)',(team,scope,reason)).rowcount
    if added:
        ev=audit(db,team,'[host]','enable_rehearsal_scope',detail=json.dumps({'scope':scope,'reason':reason},ensure_ascii=False))
        db.execute('INSERT INTO org_event_scopes VALUES(?,?)',(ev,scope))
    return {'mode':'isolated_rehearsal','team':team,'scope':scope,'new':bool(added)}


def rehearsal(db,team,scope):
    return bool(db.execute('SELECT 1 FROM org_rehearsal_scopes WHERE team=? AND scope=?',(team,scope)).fetchone())


def legacy_rehearsal_rule(db,team,scope,rule):
    return rehearsal(db,team,scope) and not db.execute(
        'SELECT 1 FROM kn_bundles WHERE team=? AND rule=?',(team,rule)).fetchone()


def require_simple_scope(db,team,scope,rule):
    from org_rules import RegistryError
    if not legacy_rehearsal_rule(db,team,scope,rule):
        raise RegistryError(422,MESSAGE)


def before_publish(db,team,member,rule,version,scope):
    from org_rules import RegistryError
    import org_knowledge
    args=(team,rule,version)
    if db.execute('SELECT 1 FROM kn_bundles WHERE team=? AND rule=? AND version=?',args).fetchone():
        org_knowledge.before_publish(db,team,member,rule,version)
    elif not (db.execute('SELECT 1 FROM org_legacy_versions WHERE team=? AND rule=? AND version=?',args).fetchone()
              or legacy_rehearsal_rule(db,team,scope,rule)):
        raise RegistryError(422,MESSAGE)
