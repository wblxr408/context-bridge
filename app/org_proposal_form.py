"""Single operation for the workbench's short, evidence-backed submission form."""
ACTIONS={'propose-reviewed'}

def execute(db,team,member,role,action,data):
    from org_knowledge import execute as knowledge
    from org_access import require_rule_scopes, require_scope
    from org_rules import RegistryError,clean
    required={'rule','scope','base','text','source','quote','operation','outside_operation','outcome'}
    optional={'source_text','fact_at'}
    if role=='agent':raise RegistryError(403,'A human member must submit this proposal')
    if not isinstance(data,dict) or not required<=data.keys() or data.keys()-required-optional or bool('source_text'in data)!=bool('fact_at'in data):
        raise RegistryError(400,'Provide a source, exact quote and two cases; new originals require a fact time and text')
    scope=clean(data['scope'],'scope');rule=clean(data['rule'],'rule')
    require_scope(db,team,member,scope,'write');require_rule_scopes(db,team,member,rule,'write')
    op=clean(data['operation'],'operation',90);outside=clean(data['outside_operation'],'outside operation',90)
    if op==outside:raise RegistryError(400,'Applicable and outside operations must differ')
    if data['outcome'] not in ('allow','deny','review'):raise RegistryError(400,'Select an applicable outcome')
    if 'source_text' in data:
        knowledge(db,team,member,role,'knowledge_sources',dict(scope=scope,source_id=data['source'],text=data['source_text'],fact_at=data['fact_at']))
    cases=[dict(id='applicable',category='in_scope',facts={'operation':op},expect=data['outcome'],evidence='original'),
           dict(id='outside',category='out_of_scope',facts={'operation':outside},expect='out_of_scope',evidence='original')]
    return knowledge(db,team,member,role,'knowledge_propose',{
        **{k:data[k] for k in ('rule','scope','base','source','text')},'cases':cases,
        'policy':{'clauses':[{'when':{'operation':op},'outcome':data['outcome']}],'default':'out_of_scope'},
        'evidence':[{'id':'original','source':data['source'],'quote':data['quote'],'stance':'support'}]})
