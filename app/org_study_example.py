"""Prepare two isolated practice workbenches and matching shared documents."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from org_rules import OrgRegistry
from org_study import execute

# The reference classification is supplied by the exercise author. The scorer
# never uses the workbench's impact list as its own ground truth.
EXAMPLES = [
    ('release','发布说明','版本标签须给出原始工单。','版本标签须同时给出工单与采纳时间。',
     ['发布核验清单@1','发布会讲稿@2','翻译词表@1','合作方摘要@1']),
    ('purchase','采购复核','报价需要供应商名称。','报价还须给出有效期限。',
     ['报价比选表@3','采购陈述附件@1','宣传物料目录@1','外部代理备忘@1'])
]


def _json(path,data,private=False):
    flags=os.O_CREAT|os.O_EXCL|os.O_WRONLY
    with os.fdopen(os.open(path,flags,0o600 if private else 0o644),'w',encoding='utf-8') as f:
        json.dump(data,f,ensure_ascii=False,indent=2)


def create(target):
    target=Path(target).resolve()
    if target.exists():
        raise ValueError('Choose a new folder; existing exercises cannot be overwritten')
    target.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        root=Path(temp)/'pack';root.mkdir(mode=0o700)
        cases=[]; gold={'reviewers':['练习题编制角色','练习题复核角色'],'cases':{}}
        for case,scope,old,new,results in EXAMPLES:
            group='练习-'+case
            db=OrgRegistry(root/(case+'.sqlite'))
            db.enable_rehearsal_scope(group,scope,reason="独立练习账本，用于历史成果影响的计时对照")
            author=db.enroll(group,'资料编制','member')['token']
            editor=db.enroll(group,'独立审核','reviewer')['token']
            participant='P2' if case=='release' else 'P1'
            access=db.enroll(group,participant,'member')
            _json(root/(case+'-access.json'),{'member':participant,'token':access['token']},private=True)
            rule='成果资料要求'
            spec=dict(rule=rule,scope=scope,source='练习规范 / 资料完整性')
            def publish(base,statement):
                version=db.execute(author,'propose',dict(spec,text=statement,base=base))['version']
                db.execute(editor,'publish',{'rule':rule,'version':version,'review_policy':'historical'})
            publish(0,old)
            db.execute(author,'use',dict(rule=rule,version=1,scope=scope,task='整理',result=results[0]))
            for task,res in zip(('编写','独立','外部'),results[1:]):
                db.execute(author,'result',dict(task=task,result=res,scope=scope))
            unrelated='独立目录规范'
            db.execute(author,'propose',dict(rule=unrelated,scope=scope,source='目录手册 §1',
                                            text='按独立说明编制目录。',base=0))
            db.execute(editor,'publish',dict(rule=unrelated,version=1))
            db.execute(author,'use',dict(rule=unrelated,scope=scope,version=1,task='独立',result=results[2]))
            db.execute(author,'derive',dict(scope=scope,task='编写',result=results[1],parent_task='整理',parent_result=results[0]))
            publish(1,new)
            material=case+'-shared.md'
            (root/material).write_text(
                f'# {scope} · 共享工作记录\n\n初版规则：{old}\n修订规则：{new}\n'
                f'此次修订要求复核此前交付。\n\n| 成果版本 | 任务记录中的依据 |\n|---|---|\n'
                f'| {results[0]} | 整理人登记使用初版规则。 |\n'
                f'| {results[1]} | 编写人登记据《{results[0]}》生成。 |\n'
                f'| {results[2]} | 此项仅按另一份独立说明编制。 |\n'
                f'| {results[3]} | 外部人未交回记录，无法核实。 |\n',encoding='utf-8')
            brief=f'{scope}规则已经修订。登记有证据表明需要复核的成果版本，保留你的提交定位。证据不足的先单列。'
            cases.append(dict(id=case,brief=brief,results=list(results),materials={'shared':material,'bridge':f'{case}.sqlite'}))
            gold['cases'][case]={'direct':[results[0]],'indirect':[results[1]],'unaffected':[results[2]],
                                 'unknown':[results[3]],'basis':f'人工设定的 {case} 演练参考分类；未披露项记未知。'}
        plan={'kind':'rehearsal','participants':['P1','P2'],'cases':cases}
        _json(root/'plan.json',plan);_json(root/'reference.json',gold,private=True)
        _json(root/'submission-template.json',{'case':'<start 返回值>','method':'<start 返回值>',
               'found':['<成果版本>'],'record':'<自己的核对记录或交付位置>'})
        execute(root/'timing.sqlite','init',None,plan)
        execute(root/'timing.sqlite','seal',None,gold)
        root.rename(target)
    return {'kind':'rehearsal','directory':str(target),'timer':'timing.sqlite','slots':4,
            'first_command':'study --db <目录>/timing.sqlite start P1'}


def cli(argv):
    p=argparse.ArgumentParser(description='Create a new, local practice kit. Contains only made-up exercise data.')
    p.add_argument('directory',type=Path)
    try:
        print(json.dumps(create(p.parse_args(argv).directory),ensure_ascii=True))
        return 0
    except (ValueError,OSError) as err:
        print(json.dumps({'error':str(err)},ensure_ascii=True),file=sys.stderr)
        return 1
